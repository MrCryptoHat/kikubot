"""Claude Code session management — the core state hub.

Manages the key mappings:
  Window→Session (window_states): which Claude session_id a window holds (keyed by window_id).
  User→Thread→Window (thread_bindings): topic-to-window bindings (1 topic = 1 window_id).

Responsibilities:
  - Persist/load state to ~/.kikubot/state.json.
  - Sync window↔session bindings from session_map.json (written by hook).
  - Resolve window IDs to ClaudeSession objects (JSONL file reading).
  - Track per-user read offsets for unread-message detection.
  - Manage thread↔window bindings for Telegram topic routing.
  - Send keystrokes to tmux windows and retrieve message history.
  - Maintain window_id→display name mapping for UI display.
  - Re-resolve stale window IDs on startup (tmux server restart recovery).

Key class: SessionManager (singleton instantiated as `session_manager`).
Key methods for thread binding access:
  - resolve_window_for_thread: Get window_id for a user's thread
  - iter_thread_bindings: Generator for iterating all (user_id, thread_id, window_id)
  - find_users_for_session: Find all users bound to a session_id
"""

import asyncio
import fcntl
import json
import os
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, Literal, TypeAlias, TypeVar

import aiofiles

from .agent_session import AgentSession
from .config import DockerAgentConfig, config
from .docker_driver import (
    AGENT_NAME_ENV,
    SUB_SESSION_PREFIX,
    docker_driver,
    sub_tmux_session,
)
from .pane_screen import PaneScreen
from .project_links import Project
from .runtimes import AgentRuntime, get_runtime
from .terminal_keys import CLEAR_KEY, EXIT_KEYS, FINAL_KEYS, KeyToken, exit_armed
from . import topic_titles
from .tmux_manager import TmuxReadError, tmux_manager
from .transcript_parser import TranscriptParser
from .utils import (
    TOPIC_ENV,
    atomic_write_json,
    is_valid_session_id,
    regular_opener,
    same_dir,
    schedule_async_json_write,
)
from .voice.safety import Reservation, VoiceBudget
from .worktrees import WorktreeMeta, agent_name, main_repo_of

logger = logging.getLogger(__name__)

# Conversations a topic's history keeps (topic_sessions): its picker shows the
# newest few; the rest stay reachable through the CLI's own /resume.
TOPIC_SESSIONS_MAX = 20
# A topic's role (/role) is context every one of its sessions carries from
# its first token: room for a page of instructions, not for a document.
TOPIC_ROLE_MAX_CHARS = 2000
# Beside a docker agent's session map, in the directory its container mounts:
# the roles of the topics its sessions serve, for its own SessionStart hook
# (docs/docker-agents.md). Keyed by binding, {"context", "resume_only"}.
DOCKER_ROLES_FILE = "topic-roles.json"

_T = TypeVar("_T")

# After typing a message + Enter: how long to let the TUI settle before
# checking that the input box emptied, and how many extra Enters to press
# while it still holds the text (see SessionManager._confirm_submitted).
SUBMIT_CHECK_DELAY = 0.7
SUBMIT_RETRIES = 2
UNSENT_IN_COMPOSER = (
    "The message was typed but the agent did not accept it — it is still "
    "in the input box. The agent may be stuck; try restarting it."
)
# How long a window unbound as gone may still be handed back to its topic.
LOST_WINDOW_TTL = 600.0  # seconds

# What the bottom menu keyboard (ReplyKeyboard) in topics looks like. One stays
# in a topic until a message replaces or removes it, so a state.json saved
# under another version re-plans the topics. 2: no longer is_persistent.
# 3: no menu at all — every topic known at that load gets a ReplyKeyboardRemove
# with its next reply (menu_clear_topics).
MENU_KEYBOARD_VERSION = 3

# Sent back when tmux couldn't be read: the window may well be alive, so this
# must not read as "the agent is gone".
TMUX_UNREADABLE = "Couldn't reach the agent's terminal just now. Please try again."
AGENT_NOT_RUNNING = (
    "The agent isn't running in its window, so the message was not sent. "
    "Bring it back with /restart."
)

# Binding-value grammar for containers: "docker:<agent>" (the agent's own
# long-lived session) and "docker:<agent>/<slug>" (a kikubot-created sub-agent
# beside it in the same container).
DOCKER_PREFIX = "docker:"

# Sub-agent slugs are filesystem/tmux/JSON-key safe by construction: lowercase
# alnum + dashes, leading alnum, ≤30 chars. Same shape as worktree slugs.
_SUB_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,29}$")


@dataclass(frozen=True)
class DockerTarget:
    """Where a docker binding points inside the container.

    ``agent`` is always the CONFIGURED agent (container, workspace mount,
    claude-home, session-map path) — a sub-agent shares all of them with its
    parent. Only ``tmux_session`` differs: the entrypoint's ``claude`` for the
    main binding, ``claude-<sub>`` for a sub-agent.
    """

    agent: DockerAgentConfig
    tmux_session: str
    sub: str | None = None


@dataclass
class WindowState:
    """Persistent state for a tmux window.

    Attributes:
        session_id: Associated agent session ID (empty if not yet detected)
        cwd: Working directory for direct file path construction
        window_name: Display name of the window
        runtime: Agent runtime this window runs — "claude" (default) or
            "codex". Orthogonal to transport; drives launch/resume, transcript
            parsing and terminal heuristics (see runtimes.py). Legacy state has
            no value → defaults to "claude", so nothing migrates.
    """

    session_id: str = ""
    cwd: str = ""
    window_name: str = ""
    runtime: str = "claude"

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "session_id": self.session_id,
            "cwd": self.cwd,
        }
        if self.window_name:
            d["window_name"] = self.window_name
        # Persist runtime only when non-default — keeps existing state.json
        # rows byte-identical (zero migration) and the file uncluttered.
        if self.runtime and self.runtime != "claude":
            d["runtime"] = self.runtime
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WindowState":
        return cls(
            session_id=data.get("session_id", ""),
            cwd=data.get("cwd", ""),
            window_name=data.get("window_name", ""),
            runtime=data.get("runtime", "claude") or "claude",
        )


# Backward-compatible alias: the descriptor is runtime-agnostic (also produced
# by CodexRuntime.list_sessions), so it lives in a neutral module. Old imports
# `from ..session import ClaudeSession` keep working.
ClaudeSession: TypeAlias = AgentSession


# Openers of "user" transcript entries that no human typed — tool plumbing,
# harness notices, kikubot's own markers. A session's newest user entry is very
# often one of these, and it makes the picker row unreadable ("<local-command-
# caveat>Caveat: The messages be…"), so the summary falls back past them.
_MACHINE_TEXT_PREFIXES = (
    "<",  # <local-command-caveat>, <command-name>, <task-notification>, …
    "[image:",
    "[request interrupted",
    "(image attached:",
    "(location shared:",
    "(contact shared:",
    "(poll shared:",
    "(quiz shared:",
    "(checklist shared:",
    "(sticker sent",
    "(dice sent:",
    "(send file:",
    "(send photo:",
    "caveat: the messages below",
)


def _is_machine_user_text(text: str) -> bool:
    """True if this "user" message is plumbing rather than something typed."""
    return text.lstrip().lower().startswith(_MACHINE_TEXT_PREFIXES)


# A picker row's title comes from these two windows of a transcript, never the
# whole file: a Claude JSONL keeps every tool result (base64 images included)
# and reaches hundreds of MB, so reading one whole per row held a topic's first
# message 36–84 s on a Mac with 0.3–1.4 GB per folder. The newest typed line is
# near the end; old-style "summary" entries sit at the top.
SESSION_TITLE_TAIL_BYTES = 4 * 1024 * 1024
SESSION_TITLE_HEAD_BYTES = 64 * 1024
# A summary entry is one short line; skipping long ones keeps json.loads off
# multi-MB tool results that merely contain the word.
_SUMMARY_LINE_MAX = 64 * 1024


def _read_session_title(path: Path) -> tuple[str, int] | None:
    """``(summary, lines read)`` of a Claude transcript, from its head and tail.

    Blocking — callers run it in a thread. The summary is the last ``summary``
    entry, else the newest user line a person typed, else the newest user
    line at all, cut to 50 chars ("Untitled" if none). The count covers only
    the lines read; it is >0 exactly when the transcript has content. None if
    the file can't be read.
    """
    try:
        with open(path, "rb", opener=regular_opener) as f:
            size = os.fstat(f.fileno()).st_size
            tail_start = max(0, size - SESSION_TITLE_TAIL_BYTES)
            f.seek(tail_start)
            tail = f.read(size - tail_start)
            head = b""
            if tail_start:
                f.seek(0)
                head = f.read(min(SESSION_TITLE_HEAD_BYTES, tail_start))
    except OSError:
        return None

    tail_lines = tail.split(b"\n")
    head_lines = head.split(b"\n")
    if tail_start:
        tail_lines = tail_lines[1:]  # starts mid-line
        head_lines = head_lines[:-1]  # ends mid-line
    tail_lines = [ln.strip() for ln in tail_lines if ln.strip()]
    head_lines = [ln.strip() for ln in head_lines if ln.strip()]
    count = len(tail_lines) + len(head_lines)
    if not count and size:
        count = 1  # one line longer than the window: still a transcript

    def entry(line: bytes) -> dict | None:
        try:
            data = json.loads(line)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def last_summary(lines: list[bytes]) -> str:
        for line in reversed(lines):
            if len(line) > _SUMMARY_LINE_MAX or b'"summary"' not in line:
                continue
            data = entry(line)
            if data and data.get("type") == "summary" and data.get("summary"):
                return str(data["summary"])
        return ""

    summary = last_summary(tail_lines) or last_summary(head_lines)
    if summary:
        return summary, count

    # Prefer something a person actually typed: a session's newest "user"
    # entry is often a caveat block, a task notification or an image
    # placeholder, which makes a picker row unreadable.
    last_user = ""
    for line in [*reversed(tail_lines), *reversed(head_lines)]:
        if b'"user"' not in line:
            continue
        data = entry(line)
        if not data or not TranscriptParser.is_user_message(data):
            continue
        parsed = TranscriptParser.parse_message(data)
        text = parsed.text.strip() if parsed else ""
        if not text:
            continue
        if not _is_machine_user_text(text):
            return text[:50], count
        last_user = last_user or text
    return (last_user[:50] if last_user else "Untitled"), count


# Settle after a key that can end the CLI, before the next pane write.
FINAL_SETTLE_SEC = 1.0
# A container's session map read is capped: it writes that file.
MAX_SESSION_MAP_CHARS = 4 * 1024 * 1024
_TEXT_ENTER_GAP = 0.06
CLEAR_PASSES = 3
_CLEAR_REDRAW_SEC = 0.12


@dataclass(frozen=True)
class _KeyWriter:
    """One resolved pane (tmux window or docker session) for a key sequence."""

    send: Callable[[list[tuple[str, bool]]], Awaitable[bool]]
    capture: Callable[[], Awaitable[str | None]]
    running: Callable[[], Awaitable[bool]]


@dataclass
class KeyDriver:
    """A pane held for one ``drive_keys`` script: read it, press keys in it."""

    capture: Callable[[], Awaitable[str | None]]  # plain text, None if unreadable
    press: Callable[[list[KeyToken]], Awaitable[tuple[int, str | None]]]


@dataclass
class SessionManager:
    """Manages session state for Claude Code.

    All internal keys use window_id (e.g. '@0', '@12') for uniqueness.
    Display names (window_name) are stored separately for UI presentation.

    window_states: window_id -> WindowState (session_id, cwd, window_name)
    user_window_offsets: user_id -> {window_id -> byte_offset}
    thread_bindings: user_id -> {thread_id -> window_id}
    window_display_names: window_id -> window_name (for display)
    group_chat_ids: "user_id:thread_id" -> group chat_id (for supergroup routing)
    """

    window_states: dict[str, WindowState] = field(default_factory=dict)
    user_window_offsets: dict[int, dict[str, int]] = field(default_factory=dict)
    thread_bindings: dict[int, dict[int, str]] = field(default_factory=dict)
    # window_id -> display name (window_name)
    window_display_names: dict[str, str] = field(default_factory=dict)
    # "user_id:thread_id" -> group chat_id (for supergroup forum topic routing)
    # IMPORTANT: This mapping is essential for supergroup/forum topic support.
    # Telegram Bot API requires group chat_id (negative number like -100xxx)
    # as the chat_id parameter when sending messages to forum topics.
    # Using user_id as chat_id will fail with "Message thread not found".
    # See: https://core.telegram.org/bots/api#sendmessage
    # History: originally added in 5afc111, erroneously removed in 26cb81f,
    # restored in PR #23.
    group_chat_ids: dict[str, int] = field(default_factory=dict)
    # Per-topic voice mode: "user_id:thread_id" keys
    voice_mode_topics: set[str] = field(default_factory=set)
    # Per-topic diff mode (/diff): "user_id:thread_id" keys. When on, the
    # bot renders the agent's edit-tool diffs (Edit/MultiEdit/Write) as a
    # red/green screenshot, one image per agent turn. Off by default — the
    # default chat stays free of tool plumbing. See handlers/diff_view.py.
    diff_mode_topics: set[str] = field(default_factory=set)
    # Task-pin mode (/pin): a user message that looks like a NEW TASK
    # (≥ config.pin_tasks_min_chars chars, sent to an idle agent) is pinned
    # in its topic, so the pinned list reads as the topic's task history.
    # ON by default everywhere (config.pin_tasks_default); this dict holds
    # only per-topic /pin overrides, keyed "user_id:thread_id" → bool.
    # See handlers/task_pin.py.
    pin_topic_overrides: dict[str, bool] = field(default_factory=dict)
    # Topics that may still hold the old bottom menu keyboard
    # ("user_id:thread_id" keys). Only a message can remove a reply keyboard,
    # so the next agent reply or reaction notice in such a topic carries
    # ReplyKeyboardRemove and drops the key; a topic created later never had
    # a keyboard and never enters. Filled once, when a state.json from before
    # MENU_KEYBOARD_VERSION 3 loads.
    menu_clear_topics: set[str] = field(default_factory=set)
    # Docker bindings whose agent the user stopped on purpose (⏹). A dead
    # agent NOT in here died with its container, and is brought back silently
    # (KIKUBOT_AUTO_RESUME_AGENTS); one in here stays down until started again.
    stopped_docker_agents: set[str] = field(default_factory=set)
    # Not persisted: topics whose tmux window died with the previous tmux
    # server, as (user_id, thread_id, session_id the window ran — "" if
    # unknown). Filled by resolve_stale_ids, drained once at boot by
    # agent_restart.resume_agents_after_boot (KIKUBOT_AUTO_RESUME_AGENTS).
    boot_orphans: list[tuple[int, int, str]] = field(default_factory=list)
    # Not persisted: tmux windows a topic was unbound from because they LOOKED
    # gone (unbind_lost_window), as window_id -> (user_id, thread_id, window
    # name, monotonic time). If such a window turns up alive, the orphan
    # janitor hands it back to its topic (take_lost_window) instead of
    # killing it — an unbind is otherwise half a kill.
    lost_windows: dict[str, tuple[int, int, str, float]] = field(default_factory=dict)
    # Topics whose agent kikubot created as an EXTRA beside an existing one —
    # the ➕ sibling flow ("user_id:thread_id" keys). Only these (and worktree
    # topics, tracked by worktree_meta) may be torn down from the panel's 🗑:
    # a main topic carries the project's whole history, and one stray tap must
    # not be able to destroy it. A docker sub-agent (docker:<agent>/<slug>) is
    # self-identifying from its binding and needs no entry here.
    sub_agent_topics: set[str] = field(default_factory=set)
    # The name a ➕ topic's agent goes by — its topic title without the mark
    # ("user_id:thread_id" keys). Its tmux window and its Claude session carry
    # it (topic_window_name), so the terminal and the chat name one agent the
    # same way; otherwise its window would be the folder name plus -2. The Bot
    # API can't read a topic's title back, so it is recorded at creation and
    # on every rename (any topic: a renamed main topic keeps its new name too).
    topic_agent_names: dict[str, str] = field(default_factory=dict)
    # "user:thread" -> the topic's title as last seen: set by the bot, or
    # created/renamed while it ran. The Bot API never tells it otherwise; a
    # sibling's or worktree's title starts with its project's (topic_titles).
    topic_titles: dict[str, str] = field(default_factory=dict)
    # The conversations each topic has run ("user_id:thread_id" → session
    # ids, newest first, at most TOPIC_SESSIONS_MAX), kept after its window
    # is gone. The window's own state dies with the window (the boot sweep
    # drops it), and a folder's sessions say nothing of which topic held them
    # once several topics share it (➕ siblings, worktree mains): the newest
    # was often another topic's. The revive takes the newest of the topic's
    # own; the picker stars them and hides other topics'. Refreshed from the
    # bindings on every save (_note_topic_sessions); dropped with the topic.
    topic_sessions: dict[str, list[str]] = field(default_factory=dict)
    # Standing instructions per topic ("user_id:thread_id" → text), set with
    # /role. The SessionStart hook reads them from state.json and hands them
    # to every Claude session the topic starts, resumes, clears or compacts,
    # so a role outlives any one session. Dropped with the topic.
    topic_roles: dict[str, str] = field(default_factory=dict)
    # Global toggle (/react): bot puts a 👀 reaction on a user message the
    # moment the agent takes it into context. Default from KIKUBOT_REACTION_ACK
    # (on); /react overrides at runtime (persisted in state.json).
    reaction_ack_enabled: bool = field(
        default_factory=lambda: config.reaction_ack_default
    )
    # Global toggle (/tables): how tables in agent replies are delivered —
    # "rich" = native Telegram tables (copyable), "image" = bordered-grid
    # screenshots. Default from KIKUBOT_TABLE_STYLE; /tables flips at runtime
    # (persisted in state.json).
    table_style: str = field(default_factory=lambda: config.table_style_default)
    # Sessions (session_id) that have already received the voice-mode ON
    # directive in their context. Persisted so that after a bot restart
    # we still know a given Claude session has the voice-style tags in
    # its context — otherwise toggling voice OFF post-restart wouldn't
    # send Claude the OFF directive and Claude would keep emitting
    # [warmly] / [pause] tags from its stale context.
    # A new session_id (e.g. after /clear) naturally won't be in the set,
    # so the directive is re-sent automatically.
    voice_announced_sessions: set[str] = field(default_factory=set)
    # Daily TTS character budget — global, persisted, defensive backstop
    # against any future replay/retry leak that bypasses Layer 1+2. When
    # exhausted, voice auto-disables in every topic until the local midnight
    # rollover. See voice/safety.py for the rationale.
    voice_budget: VoiceBudget = field(default_factory=VoiceBudget)
    # In-memory generation state per binding (binding → monotonic timestamp of
    # last "active" signal). Drives the Telegram typing indicator: True means
    # Claude is mid-turn for that binding. Set on user input (send_to_window),
    # refreshed on each inbound JSONL event, cleared on final assistant text
    # or interactive-UI detection. Not persisted — a bot restart just delays
    # typing until the next event.
    _generating: dict[str, float] = field(default_factory=dict)
    # Per-binding asyncio locks serializing multi-step pane writes (chunked
    # typing + pacing delays + Enter). Concurrent writers — parallel update
    # handlers, media, reaction confirm, restart
    # sequences — would otherwise interleave inside one prompt. Runtime-only.
    _send_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    # binding -> monotonic time of the last key that can end the CLI (Enter,
    # Ctrl-C/D). An agent that quits takes 0.5–2 s to let go of its terminal,
    # and keys typed meanwhile wait in the tty for the shell; the next writer
    # waits FINAL_SETTLE_SEC out before its agent-running check.
    _final_key_at: dict[str, float] = field(default_factory=dict)
    # DOCKER_ROLES_FILE path -> what was last written there (None until the
    # first save looks). Runtime-only: a restart writes each file once more.
    _docker_roles_written: dict[Path, dict[str, Any] | None] = field(
        default_factory=dict
    )
    # binding -> monotonic time of its deliberate stop mark, this process only
    # (see note_docker_agent_running).
    _stopped_at: dict[str, float] = field(default_factory=dict)
    # Live-dashboard message_ids per docker-agent (agent_name → telegram
    # message_id in the shared LIVE_DASHBOARD_THREAD_ID topic). Persisted
    # so a bot restart edits the existing message instead of leaving a
    # duplicate. Owned entirely by kikubot — the daemon's browser-live.json
    # contract is unchanged.
    live_dashboard_message_ids: dict[str, int] = field(default_factory=dict)
    # Learned topic→directory memory: user_id -> {thread_id -> directory}.
    # A topic's thread_id is permanent (the root message id), independent of
    # the topic's display name. Whenever a topic is bound to a tmux directory
    # we record it here, so a later message in the same topic — after its
    # window died, tmux restarted, or the topic was renamed to something that
    # no longer name-matches a folder — auto-rebinds to the same directory
    # instead of dropping back to the directory browser. This is the reliable,
    # name-independent half of auto-bind; the name match is just a convenience
    # for never-before-bound topics. Docker bindings are not recorded (their
    # lifecycle is the container's, not a tmux window's).
    thread_directory_memory: dict[int, dict[int, str]] = field(default_factory=dict)
    # Companion to thread_directory_memory: user_id -> {thread_id -> runtime}.
    # Remembers which agent CLI the topic ran, so the memory rebind relaunches
    # the SAME runtime (a codex topic must not silently come back as Claude
    # after its window dies). Absent entry = "claude" (legacy rows predate the
    # runtime axis). Kept as a parallel map so old state.json files load
    # unchanged.
    thread_runtime_memory: dict[int, dict[int, str]] = field(default_factory=dict)
    # Last seen CLI version per runtime name (the self-update canary's
    # persistence): runtime → `--version` first line. Compared periodically by
    # status_polling's version watcher; a change means every TUI anchor is now
    # unverified against the new build, so it's surfaced instead of drifting.
    runtime_versions: dict[str, str] = field(default_factory=dict)
    # Worktree-agent metadata: user_id -> {thread_id -> WorktreeMeta}. Keyed by
    # the permanent thread_id (same as every other per-topic structure), so the
    # teardown guard — which receives (user, thread) — looks it up directly,
    # with no dependence on the unstable @id or a derived cwd. Holds only what
    # git can't recover (human task name, base branch, worktree path). A normal
    # tmux topic has no entry here; deleting the whole map degrades worktree
    # topics to plain tmux topics without breaking routing.
    worktree_meta: dict[int, dict[int, WorktreeMeta]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._load_state()

    # --- Generation state (drives Telegram typing indicator) ---

    def mark_generating(self, binding: str) -> None:
        """Mark/refresh a binding as actively generating."""
        self._generating[binding] = time.monotonic()

    def mark_idle(self, binding: str) -> None:
        """Mark a binding as idle (final text, interactive UI, session end)."""
        self._generating.pop(binding, None)

    # --- Live-dashboard message_id tracking (per docker agent) ---

    def get_dashboard_message_id(self, agent_name: str) -> int | None:
        """Return the persisted live-dashboard message_id for an agent, or None."""
        return self.live_dashboard_message_ids.get(agent_name)

    def set_dashboard_message_id(self, agent_name: str, message_id: int) -> None:
        """Record the live-dashboard message_id for an agent. Persisted."""
        if self.live_dashboard_message_ids.get(agent_name) == message_id:
            return
        self.live_dashboard_message_ids[agent_name] = message_id
        self._save_state()

    def clear_dashboard_message_id(self, agent_name: str) -> None:
        """Drop the persisted live-dashboard message_id for an agent (e.g.
        after Telegram returned 'message to edit not found'). Persisted."""
        if self.live_dashboard_message_ids.pop(agent_name, None) is not None:
            self._save_state()

    def is_generating(self, binding: str, *, stale_after: float = 60.0) -> bool:
        """Return True if the binding is actively generating.

        Auto-clears the flag if no refresh arrived within ``stale_after``
        seconds — safety net for missed end-of-turn events so a stuck True
        doesn't keep typing alive forever.
        """
        ts = self._generating.get(binding)
        if ts is None:
            return False
        if time.monotonic() - ts > stale_after:
            self._generating.pop(binding, None)
            return False
        return True

    def _save_state(self) -> None:
        """Persist in-memory state to disk without blocking the event loop.

        The snapshot itself is built synchronously (just dict comprehensions
        over in-memory state — cheap and coherent relative to the caller's
        view). The actual disk write + fsync is handed to a background
        single-thread writer via ``schedule_async_json_write``, so callers
        like ``set_status_msg`` or ``update_user_window_offset`` that fire
        many times per second do not stall asyncio with fsync latency.

        Ordering is preserved by the writer's single-thread executor: a
        snapshot submitted later always lands on disk after an earlier one.
        Drain on shutdown via ``shutdown_async_writer``.
        """
        self._note_topic_sessions()
        self._sync_docker_roles()
        state: dict[str, Any] = {
            "window_states": {k: v.to_dict() for k, v in self.window_states.items()},
            "user_window_offsets": {
                str(uid): offsets for uid, offsets in self.user_window_offsets.items()
            },
            "thread_bindings": {
                str(uid): {str(tid): wid for tid, wid in bindings.items()}
                for uid, bindings in self.thread_bindings.items()
            },
            "window_display_names": self.window_display_names,
            "group_chat_ids": self.group_chat_ids,
            "voice_mode_topics": sorted(self.voice_mode_topics),
            "diff_mode_topics": sorted(self.diff_mode_topics),
            "pin_topic_overrides": dict(sorted(self.pin_topic_overrides.items())),
            "menu_clear_topics": sorted(self.menu_clear_topics),
            "menu_keyboard_version": MENU_KEYBOARD_VERSION,
            "stopped_docker_agents": sorted(self.stopped_docker_agents),
            "sub_agent_topics": sorted(self.sub_agent_topics),
            "topic_agent_names": dict(sorted(self.topic_agent_names.items())),
            "topic_titles": dict(sorted(self.topic_titles.items())),
            "topic_sessions": {
                k: list(v) for k, v in sorted(self.topic_sessions.items())
            },
            "topic_roles": dict(sorted(self.topic_roles.items())),
            "reaction_ack_enabled": self.reaction_ack_enabled,
            "table_style": self.table_style,
            "voice_announced_sessions": sorted(self.voice_announced_sessions),
            "live_dashboard_message_ids": dict(self.live_dashboard_message_ids),
            "thread_directory_memory": {
                str(uid): {str(tid): d for tid, d in dirs.items()}
                for uid, dirs in self.thread_directory_memory.items()
            },
            "thread_runtime_memory": {
                str(uid): {str(tid): r for tid, r in rts.items()}
                for uid, rts in self.thread_runtime_memory.items()
            },
            "runtime_versions": dict(self.runtime_versions),
            "worktree_meta": {
                str(uid): {str(tid): m.to_dict() for tid, m in metas.items()}
                for uid, metas in self.worktree_meta.items()
            },
        }
        schedule_async_json_write(config.state_file, state)
        logger.debug("State save scheduled for %s", config.state_file)

    def _is_window_id(self, key: str) -> bool:
        """Check if a key looks like a tmux window ID (e.g. '@0', '@12')."""
        return key.startswith("@") and len(key) > 1 and key[1:].isdigit()

    @staticmethod
    def _is_docker_binding(value: str) -> bool:
        """Check if a binding value points to a docker-agent (prefix form)."""
        return value.startswith(DOCKER_PREFIX) and len(value) > len(DOCKER_PREFIX)

    @staticmethod
    def split_docker_binding(value: str) -> tuple[str, str | None] | None:
        """``docker:<agent>[/<sub>]`` → ``(agent, sub|None)``; None if not one.

        The optional ``/<sub>`` names a **sub-agent**: a second Claude Code
        process in the SAME container (own tmux session, same /workspace, same
        claude-home). The slug is validated here — it ends up in a tmux session
        name and in a session_map key written from inside the container, so a
        malformed one is rejected rather than propagated.
        """
        if not SessionManager._is_docker_binding(value):
            return None
        rest = value[len(DOCKER_PREFIX) :]
        agent, sep, sub = rest.partition("/")
        if not agent:
            return None
        if not sep:
            return agent, None
        if not _SUB_SLUG_RE.match(sub):
            return None
        return agent, sub

    def find_sub_agent_binding(self, name: str) -> str | None:
        """``<agent>/<slug>`` or ``<agent>-<slug>`` → its known sub-agent binding.

        The way back for a sub-agent topic that lost its binding: /bind only
        knew configured agents, so ``docker:<agent>/<slug>`` was unreachable
        from the UI. Accepts both the binding spelling and the topic/display
        spelling (``assistant-notes``). Only a sub-agent kikubot already knows
        (a ``window_states`` row — kept through an involuntary unbind, dropped
        by teardown) resolves: kikubot is the only thing that creates siblings,
        so an arbitrary slug must not conjure one.
        """
        lname = name.strip().lower()
        candidates: list[tuple[DockerAgentConfig, str]] = []
        if "/" in lname:
            agent_part, _, slug = lname.partition("/")
            agent = config.get_docker_agent(agent_part)
            if agent:
                candidates.append((agent, slug))
        else:
            # Longest agent name first: with agents "a" and "a-b", "a-b-x"
            # is a sub of "a-b", not sub "b-x" of "a".
            for agent in sorted(
                config.docker_agents, key=lambda a: len(a.name), reverse=True
            ):
                prefix = agent.name.lower() + "-"
                if lname.startswith(prefix):
                    candidates.append((agent, lname[len(prefix) :]))
        for agent, slug in candidates:
            binding = f"{DOCKER_PREFIX}{agent.name}/{slug}"
            if self.split_docker_binding(binding) and binding in self.window_states:
                return binding
        return None

    def resolve_docker_target(self, value: str) -> "DockerTarget | None":
        """Resolve a docker binding to its container + in-container tmux session.

        The single seam every docker call site uses instead of re-deriving
        ``config.get_docker_agent(value[len("docker:"):])`` — that shape is
        blind to sub-agents (``docker:<agent>/<slug>``), which share the parent
        agent's container/workspace/claude-home but live in their own tmux
        session. Returns None when the flag is off or the agent is unknown.
        """
        parsed = self.split_docker_binding(value)
        if parsed is None:
            return None
        agent_name, sub = parsed
        agent = config.get_docker_agent(agent_name)
        if agent is None:
            return None
        return DockerTarget(
            agent=agent,
            tmux_session=sub_tmux_session(sub) if sub else docker_driver.tmux_session,
            sub=sub,
        )

    def is_docker_sub_agent(self, value: str) -> bool:
        """True iff the binding is a sub-agent (``docker:<agent>/<slug>``).

        Sub-agents are kikubot-created and kikubot-owned: unlike a main docker
        binding (whose lifecycle is the container's), closing their topic kills
        their tmux session and drops their state.
        """
        parsed = self.split_docker_binding(value)
        return parsed is not None and parsed[1] is not None

    def resolve_binding(
        self, user_id: int, thread_id: int | None
    ) -> tuple[Literal["tmux", "docker"], str] | None:
        """Resolve a thread binding to its transport type and target.

        Returns:
          ("tmux", "@12")       — bound to tmux window @12
          ("docker", "assistant") — bound to docker agent "assistant"
          ("docker", "assistant/notes") — bound to a sub-agent of that agent
          None                  — no binding for this thread

        Callers can branch on the type to pick the right transport
        (tmux send-keys vs docker exec) without inspecting string shapes
        themselves. Existing `@<id>` binding values continue to resolve
        as ("tmux", ...) unchanged — adding this method does not alter
        stored state or behavior for legacy bindings.
        """
        if thread_id is None:
            return None
        value = self.get_window_for_thread(user_id, thread_id)
        if not value:
            return None
        if self._is_docker_binding(value):
            return "docker", value[len(DOCKER_PREFIX) :]
        return "tmux", value

    async def resolve_agent_binding(self, name: str) -> str | None:
        """Resolve a bare agent name to a binding value for name-addressed sends.

        Used by the ``/inject`` endpoint, which addresses agents by
        name rather than by topic/thread. Resolution order:

          - a configured docker agent → ``docker:<name>`` (always
            resolvable; the container's liveness is the send path's
            concern, surfaced later as an availability error);
          - else a live host tmux window named ``<name>`` → its ``@<id>``;
          - neither → ``None``.

        The asymmetry is deliberate: a docker agent is a permanent fixture
        (so "down" is an availability failure at send time), whereas a host
        tmux agent exists only while running — no window means the agent
        simply isn't up, which the caller reports distinctly from "not in
        allowlist". Routing onwards is transport-agnostic via
        ``send_to_window``; this method only picks the binding shape.
        """
        if config.get_docker_agent(name) is not None:
            return f"docker:{name}"
        window = await tmux_manager.find_window_by_name(name)
        if window is not None:
            return window.window_id
        return None

    def _load_state(self) -> None:
        """Load state synchronously during initialization.

        Detects old-format state (window_name keys without '@' prefix) and
        marks for migration on next startup re-resolution.
        """
        if config.state_file.exists():
            try:
                state = json.loads(config.state_file.read_text())
                self.window_states = {
                    k: WindowState.from_dict(v)
                    for k, v in state.get("window_states", {}).items()
                }
                self.user_window_offsets = {
                    int(uid): offsets
                    for uid, offsets in state.get("user_window_offsets", {}).items()
                }
                self.thread_bindings = {
                    int(uid): {int(tid): wid for tid, wid in bindings.items()}
                    for uid, bindings in state.get("thread_bindings", {}).items()
                }
                self.window_display_names = state.get("window_display_names", {})
                self.thread_directory_memory = {
                    int(uid): {int(tid): d for tid, d in dirs.items()}
                    for uid, dirs in state.get("thread_directory_memory", {}).items()
                }
                self.thread_runtime_memory = {
                    int(uid): {int(tid): r for tid, r in rts.items()}
                    for uid, rts in state.get("thread_runtime_memory", {}).items()
                }
                self.runtime_versions = {
                    str(k): str(v) for k, v in state.get("runtime_versions", {}).items()
                }
                self.group_chat_ids = {
                    k: int(v) for k, v in state.get("group_chat_ids", {}).items()
                }
                self.voice_mode_topics = set(state.get("voice_mode_topics", []))
                self.diff_mode_topics = set(state.get("diff_mode_topics", []))
                self.pin_topic_overrides = {
                    str(k): bool(v)
                    for k, v in state.get("pin_topic_overrides", {}).items()
                }
                # Legacy shape (pre default-on): a list of opted-in topics.
                for key in state.get("pin_mode_topics", []):
                    self.pin_topic_overrides.setdefault(str(key), True)
                if state.get("menu_keyboard_version", 1) == MENU_KEYBOARD_VERSION:
                    self.menu_clear_topics = set(state.get("menu_clear_topics", []))
                else:
                    # Saved while topics got a menu: any topic we know may hold
                    # one. menu_shown_topics alone misses some — version 2
                    # started it empty while the old keyboards stayed put.
                    self.menu_clear_topics = set(state.get("menu_shown_topics", []))
                    for per_user in (
                        self.thread_bindings,
                        self.thread_directory_memory,
                    ):
                        for uid, threads in per_user.items():
                            self.menu_clear_topics.update(f"{uid}:{t}" for t in threads)
                self.stopped_docker_agents = set(state.get("stopped_docker_agents", []))
                self.sub_agent_topics = set(state.get("sub_agent_topics", []))
                self.topic_agent_names = {
                    str(k): str(v)
                    for k, v in state.get("topic_agent_names", {}).items()
                }
                self.topic_titles = {
                    str(k): str(v) for k, v in state.get("topic_titles", {}).items()
                }
                self.topic_sessions = {}
                for k, ids in state.get("topic_sessions", {}).items():
                    # A plain id: a state file from before the history.
                    ids = [ids] if isinstance(ids, str) else list(ids or [])
                    valid = [str(i) for i in ids if is_valid_session_id(str(i))]
                    if valid:
                        self.topic_sessions[str(k)] = valid[:TOPIC_SESSIONS_MAX]
                self.topic_roles = {
                    str(k): str(v) for k, v in state.get("topic_roles", {}).items()
                }
                self.reaction_ack_enabled = bool(
                    state.get("reaction_ack_enabled", config.reaction_ack_default)
                )
                _ts = state.get("table_style")
                self.table_style = (
                    _ts if _ts in ("rich", "image") else config.table_style_default
                )
                self.voice_announced_sessions = set(
                    state.get("voice_announced_sessions", [])
                )
                self.voice_budget = VoiceBudget.from_dict(
                    state.get("voice_budget"), config.tts_daily_budget_usd
                )
                self.live_dashboard_message_ids = {
                    str(k): int(v)
                    for k, v in state.get("live_dashboard_message_ids", {}).items()
                }
                self.worktree_meta = {
                    int(uid): {
                        int(tid): WorktreeMeta.from_dict(m) for tid, m in metas.items()
                    }
                    for uid, metas in state.get("worktree_meta", {}).items()
                }

                # Detect old format: keys that don't look like window IDs.
                # docker:<agent> bindings are a valid non-window-id form and
                # must not be mistaken for an old window-name key.
                needs_migration = False
                for k in self.window_states:
                    if not self._is_window_id(k) and not self._is_docker_binding(k):
                        needs_migration = True
                        break
                if not needs_migration:
                    for bindings in self.thread_bindings.values():
                        for wid in bindings.values():
                            if not self._is_window_id(
                                wid
                            ) and not self._is_docker_binding(wid):
                                needs_migration = True
                                break
                        if needs_migration:
                            break

                if needs_migration:
                    logger.info(
                        "Detected old-format state (window_name keys), "
                        "will re-resolve on startup"
                    )
                    pass

            # TypeError/AttributeError/KeyError cover STRUCTURALLY wrong
            # state (valid JSON, wrong shapes — e.g. a hand-edited file where
            # a dict became a list): those used to escape this handler and
            # crash the bot at boot with a bare traceback.
            except (
                json.JSONDecodeError,
                ValueError,
                TypeError,
                AttributeError,
                KeyError,
            ) as e:
                logger.warning("Failed to load state: %s", e)
                self.window_states = {}
                self.user_window_offsets = {}
                self.thread_bindings = {}
                self.window_display_names = {}
                self.thread_directory_memory = {}
                self.thread_runtime_memory = {}
                self.runtime_versions = {}
                self.group_chat_ids = {}
                self.voice_mode_topics = set()
                self.diff_mode_topics = set()
                self.pin_topic_overrides = {}
                self.menu_clear_topics = set()
                self.stopped_docker_agents = set()
                self.sub_agent_topics = set()
                self.topic_agent_names = {}
                self.topic_titles = {}
                self.topic_sessions = {}
                self.topic_roles = {}
                self.reaction_ack_enabled = config.reaction_ack_default
                self.table_style = config.table_style_default
                self.voice_announced_sessions = set()
                self.voice_budget = VoiceBudget(
                    daily_limit_usd=config.tts_daily_budget_usd
                )
                self.live_dashboard_message_ids = {}
                self.worktree_meta = {}

    async def resolve_stale_ids(self) -> None:
        """Re-resolve persisted window IDs against live tmux windows.

        Called on startup. Handles two cases:
        1. Old-format migration: window_name keys → window_id keys
        2. Stale IDs: window_id no longer exists but display name matches a live window

        Builds {window_name: window_id} from live windows, then remaps or drops entries.
        """
        try:
            windows = await tmux_manager.list_windows()
        except TmuxReadError:
            # Every binding would read as stale and be dropped. Keep them; the
            # status poll unbinds the really dead ones once tmux answers.
            logger.warning("Startup: tmux unreadable, stale-id resolution skipped")
            return
        live_by_name: dict[str, str] = {}  # window_name -> window_id
        live_ids: set[str] = set()
        for w in windows:
            live_by_name[w.window_name] = w.window_id
            live_ids.add(w.window_id)

        changed = False

        # --- Migrate window_states ---
        new_window_states: dict[str, WindowState] = {}
        # Dropped window → the session it ran, for boot auto-resume.
        dead_sessions: dict[str, str] = {}
        for key, ws in self.window_states.items():
            if self._is_docker_binding(key):
                # Docker-agent state lives outside tmux; keep verbatim.
                new_window_states[key] = ws
                continue
            if self._is_window_id(key):
                if key in live_ids:
                    new_window_states[key] = ws
                else:
                    # Stale ID — try re-resolve by display name
                    display = self.window_display_names.get(key, ws.window_name or key)
                    new_id = live_by_name.get(display)
                    if new_id:
                        logger.info(
                            "Re-resolved stale window_id %s -> %s (name=%s)",
                            key,
                            new_id,
                            display,
                        )
                        new_window_states[new_id] = ws
                        ws.window_name = display
                        self.window_display_names[new_id] = display
                        self.window_display_names.pop(key, None)
                        changed = True
                    else:
                        logger.info(
                            "Dropping stale window_state: %s (name=%s)", key, display
                        )
                        dead_sessions[key] = ws.session_id
                        changed = True
            else:
                # Old format: key is window_name
                new_id = live_by_name.get(key)
                if new_id:
                    logger.info("Migrating window_state key %s -> %s", key, new_id)
                    ws.window_name = key
                    new_window_states[new_id] = ws
                    self.window_display_names[new_id] = key
                    changed = True
                else:
                    logger.info(
                        "Dropping old-format window_state: %s (no live window)", key
                    )
                    changed = True
        self.window_states = new_window_states

        # --- Migrate thread_bindings ---
        for uid, bindings in self.thread_bindings.items():
            new_bindings: dict[int, str] = {}
            for tid, val in bindings.items():
                if self._is_docker_binding(val):
                    # Docker bindings have no tmux window to re-resolve.
                    new_bindings[tid] = val
                    continue
                if self._is_window_id(val):
                    if val in live_ids:
                        new_bindings[tid] = val
                    else:
                        display = self.window_display_names.get(val, val)
                        new_id = live_by_name.get(display)
                        if new_id:
                            logger.info(
                                "Re-resolved thread binding %s -> %s (name=%s)",
                                val,
                                new_id,
                                display,
                            )
                            new_bindings[tid] = new_id
                            self.window_display_names[new_id] = display
                            changed = True
                        else:
                            logger.info(
                                "Dropping stale thread binding: user=%d, thread=%d, wid=%s",
                                uid,
                                tid,
                                val,
                            )
                            self.boot_orphans.append(
                                (uid, tid, dead_sessions.get(val, ""))
                            )
                            changed = True
                else:
                    # Old format: val is window_name
                    new_id = live_by_name.get(val)
                    if new_id:
                        logger.info("Migrating thread binding %s -> %s", val, new_id)
                        new_bindings[tid] = new_id
                        self.window_display_names[new_id] = val
                        changed = True
                    else:
                        logger.info(
                            "Dropping old-format thread binding: user=%d, thread=%d, name=%s",
                            uid,
                            tid,
                            val,
                        )
                        changed = True
            self.thread_bindings[uid] = new_bindings

        # Remove empty user entries
        empty_users = [uid for uid, b in self.thread_bindings.items() if not b]
        for uid in empty_users:
            del self.thread_bindings[uid]

        # --- Migrate user_window_offsets ---
        for uid, offsets in self.user_window_offsets.items():
            new_offsets: dict[str, int] = {}
            for key, offset in offsets.items():
                if self._is_docker_binding(key):
                    new_offsets[key] = offset
                    continue
                if self._is_window_id(key):
                    if key in live_ids:
                        new_offsets[key] = offset
                    else:
                        display = self.window_display_names.get(key, key)
                        new_id = live_by_name.get(display)
                        if new_id:
                            new_offsets[new_id] = offset
                            changed = True
                        else:
                            changed = True
                else:
                    new_id = live_by_name.get(key)
                    if new_id:
                        new_offsets[new_id] = offset
                        changed = True
                    else:
                        changed = True
            self.user_window_offsets[uid] = new_offsets

        if changed:
            self._save_state()
            logger.info("Startup re-resolution complete")

        # Clean up session_map.json: stale window IDs and old-format keys
        await self._cleanup_stale_session_map_entries(live_ids)
        await self._cleanup_old_format_session_map_keys()

    @staticmethod
    def _locked_session_map_rmw(mutate: Callable[[dict], bool]) -> None:
        """Read-modify-write session_map.json under the hook's flock.

        The SessionStart hook does its own flock'd RMW on this file; the
        bot's cleanup passes used to read/write it lock-free, so a hook
        firing between the bot's read and write had its fresh entry
        silently erased — that agent's replies never delivered until the
        next SessionStart. Sync by design (flock is not awaitable); called
        via asyncio.to_thread from the async cleanups. ``mutate`` returns
        True when the map changed and must be written back.
        """
        map_file = config.session_map_file
        if not map_file.exists():
            return
        lock_path = map_file.with_suffix(".lock")
        try:
            with open(lock_path, "w") as lock_f:
                fcntl.flock(lock_f, fcntl.LOCK_EX)
                try:
                    try:
                        session_map = json.loads(map_file.read_text())
                    except (json.JSONDecodeError, OSError):
                        return
                    if not isinstance(session_map, dict):
                        return
                    if mutate(session_map):
                        atomic_write_json(map_file, session_map)
                finally:
                    fcntl.flock(lock_f, fcntl.LOCK_UN)
        except OSError as e:
            logger.warning("session_map cleanup skipped (lock/IO): %s", e)

    async def _cleanup_old_format_session_map_keys(self) -> None:
        """Remove old-format keys (window_name instead of @window_id) from session_map.json."""

        def _mutate(session_map: dict) -> bool:
            prefix = f"{config.tmux_session_name}:"
            old_keys = [
                key
                for key in session_map
                if key.startswith(prefix) and not self._is_window_id(key[len(prefix) :])
            ]
            for key in old_keys:
                del session_map[key]
            if old_keys:
                logger.info(
                    "Cleaned up %d old-format session_map keys: %s",
                    len(old_keys),
                    old_keys,
                )
            return bool(old_keys)

        await asyncio.to_thread(self._locked_session_map_rmw, _mutate)

    async def _cleanup_stale_session_map_entries(self, live_ids: set[str]) -> None:
        """Remove entries for tmux windows that no longer exist.

        When windows are closed externally (outside kikubot), session_map.json
        retains orphan references. This cleanup removes entries whose window_id
        is not in the current set of live tmux windows.
        """

        def _mutate(session_map: dict) -> bool:
            prefix = f"{config.tmux_session_name}:"
            stale_keys = [
                key
                for key in session_map
                if key.startswith(prefix)
                and self._is_window_id(key[len(prefix) :])
                and key[len(prefix) :] not in live_ids
            ]
            for key in stale_keys:
                del session_map[key]
                logger.info("Removed stale session_map entry: %s", key)
            if stale_keys:
                logger.info(
                    "Cleaned up %d stale session_map entries "
                    "(windows no longer in tmux)",
                    len(stale_keys),
                )
            return bool(stale_keys)

        await asyncio.to_thread(self._locked_session_map_rmw, _mutate)

    # --- Display name management ---

    def get_display_name(self, window_id: str) -> str:
        """Get display name for a window_id, fallback to window_id itself."""
        return self.window_display_names.get(window_id, window_id)

    def update_display_name(self, window_id: str, new_name: str) -> None:
        """Update the display name for a window and persist state."""
        self.window_display_names[window_id] = new_name
        # Also update WindowState.window_name if it exists
        if window_id in self.window_states:
            self.window_states[window_id].window_name = new_name
        self._save_state()
        logger.info("Updated display name: window_id %s -> '%s'", window_id, new_name)

    # --- Group chat ID management (supergroup forum topic routing) ---

    def set_group_chat_id(
        self, user_id: int, thread_id: int | None, chat_id: int
    ) -> None:
        """Store the group chat_id for a user+thread combination.

        In supergroups with forum topics, messages must be sent to the group's
        chat_id (negative number like -100xxx) rather than the user's personal ID.
        Telegram's Bot API rejects message_thread_id when chat_id is a private
        user ID — the thread only exists within the group context.

        DO NOT REMOVE this method or the group_chat_ids mapping.
        Without it, all outbound messages in forum topics fail with
        "Message thread not found". See commit history: 5afc111 → 26cb81f → PR #23.
        """
        tid = thread_id or 0
        key = f"{user_id}:{tid}"
        if self.group_chat_ids.get(key) != chat_id:
            self.group_chat_ids[key] = chat_id
            self._save_state()
            logger.debug(
                "Stored group chat_id: user=%d, thread=%s, chat_id=%d",
                user_id,
                thread_id,
                chat_id,
            )

    def resolve_chat_id(self, user_id: int, thread_id: int | None = None) -> int:
        """Resolve the correct chat_id for sending messages.

        Returns the stored group chat_id when a thread_id is present and a
        mapping exists, otherwise falls back to user_id (for private chats).

        Every outbound Telegram API call (send_message, edit_message_text,
        delete_message, send_chat_action, edit_forum_topic, etc.) MUST use
        this method instead of raw user_id. Using user_id directly breaks
        supergroup forum topic routing.
        """
        if thread_id is not None:
            key = f"{user_id}:{thread_id}"
            group_id = self.group_chat_ids.get(key)
            if group_id is not None:
                return group_id
        return user_id

    def is_voice_mode(self, user_id: int, thread_id: int | None) -> bool:
        """Check if voice mode is enabled for a topic."""
        if thread_id is None:
            return False
        return f"{user_id}:{thread_id}" in self.voice_mode_topics

    def toggle_voice_mode(self, user_id: int, thread_id: int) -> bool:
        """Toggle voice mode for a topic. Returns new state (True=on)."""
        key = f"{user_id}:{thread_id}"
        if key in self.voice_mode_topics:
            self.voice_mode_topics.discard(key)
            self._save_state()
            return False
        self.voice_mode_topics.add(key)
        self._save_state()
        return True

    def is_diff_mode(self, user_id: int, thread_id: int | None) -> bool:
        """Check if diff-screenshot mode (/diff) is enabled for a topic."""
        if thread_id is None:
            return False
        return f"{user_id}:{thread_id}" in self.diff_mode_topics

    def toggle_diff_mode(self, user_id: int, thread_id: int) -> bool:
        """Toggle diff-screenshot mode for a topic. Returns new state (True=on)."""
        key = f"{user_id}:{thread_id}"
        if key in self.diff_mode_topics:
            self.diff_mode_topics.discard(key)
            self._save_state()
            return False
        self.diff_mode_topics.add(key)
        self._save_state()
        return True

    def is_pin_mode(self, user_id: int, thread_id: int | None) -> bool:
        """Task-pin mode for a topic: /pin override, else the global default."""
        if thread_id is None:
            return False
        return self.pin_topic_overrides.get(
            f"{user_id}:{thread_id}", config.pin_tasks_default
        )

    def toggle_pin_mode(self, user_id: int, thread_id: int) -> bool:
        """Toggle task-pin mode for a topic. Returns new state (True=on)."""
        new_state = not self.is_pin_mode(user_id, thread_id)
        self.pin_topic_overrides[f"{user_id}:{thread_id}"] = new_state
        self._save_state()
        return new_state

    def menu_needs_clearing(self, user_id: int, thread_id: int | None) -> bool:
        """May this topic still hold the old bottom menu keyboard?"""
        if thread_id is None:
            return False
        return f"{user_id}:{thread_id}" in self.menu_clear_topics

    def mark_menu_cleared(self, user_id: int, thread_id: int) -> None:
        """Record that a message removing the menu keyboard reached this topic."""
        key = f"{user_id}:{thread_id}"
        if key in self.menu_clear_topics:
            self.menu_clear_topics.discard(key)
            self._save_state()

    def mark_sub_agent_topic(self, user_id: int, thread_id: int) -> None:
        """Record that this topic's agent was created as an extra (➕ sibling)."""
        key = f"{user_id}:{thread_id}"
        if key not in self.sub_agent_topics:
            self.sub_agent_topics.add(key)
            self._save_state()

    def clear_sub_agent_topic(self, user_id: int, thread_id: int) -> None:
        """Forget the extra-agent flag (topic closed/deleted)."""
        key = f"{user_id}:{thread_id}"
        if key in self.sub_agent_topics:
            self.sub_agent_topics.discard(key)
            self._save_state()

    def set_topic_agent_name(self, user_id: int, thread_id: int, name: str) -> None:
        """Record the name this topic's agent goes by (see topic_window_name)."""
        self.topic_agent_names[f"{user_id}:{thread_id}"] = name
        self._save_state()

    def set_topic_title(self, user_id: int, thread_id: int, title: str) -> None:
        """Record a topic's title as just set (see ``topic_titles``)."""
        key = f"{user_id}:{thread_id}"
        if title and self.topic_titles.get(key) != title:
            self.topic_titles[key] = title
            self._save_state()

    def project_title(self, user_id: int, thread_id: int | None, fallback: str) -> str:
        """The project part for a topic made from this one (➕, 🌳): its title's
        left part, else ``fallback`` (the agent or folder name) when the bot
        never saw the title."""
        if thread_id is None:
            return fallback
        key = f"{user_id}:{thread_id}"
        known = self.topic_titles.get(key) or self.topic_agent_names.get(key)
        return topic_titles.project(known) if known else fallback

    async def topic_project(self, user_id: int, thread_id: int) -> Project | None:
        """The project this topic works on, whether or not its agent runs.

        A container is one project with all its siblings (they share its
        files); a 🌳 worktree belongs to its base repo; any other topic to the
        folder it was started in — not to the window's current cwd, which
        follows the agent into subfolders. None: the bot never saw a folder.
        """
        docker = self.split_docker_binding(
            self.get_window_for_thread(user_id, thread_id) or ""
        )
        if docker:
            agent = docker[0]
            return Project(
                f"docker:{agent}", self.project_title(user_id, thread_id, agent)
            )
        meta = self.get_worktree_meta(user_id, thread_id)
        folder = (
            meta.repo if meta else self.get_remembered_directory(user_id, thread_id)
        )
        if not folder:
            return None
        # In a thread: the folder may be on a network mount.
        root = await asyncio.to_thread(main_repo_of, Path(folder))
        return Project(f"dir:{root}", self.project_title(user_id, thread_id, root.name))

    def topic_window_name(self, user_id: int, thread_id: int | None) -> str | None:
        """The window name for this topic's agent: its title without the mark.

        The recorded name — a ➕ sibling's from its creation, any topic's from
        its last rename — else a 🌳 worktree's built from its meta. None for a
        main topic never renamed: its window takes the folder name. Whitespace
        is collapsed, so a title can't put a newline
        into a tmux listing; the cap mirrors Telegram's 128 minus «🌳 ».
        """
        if thread_id is None:
            return None
        name = self.topic_agent_names.get(f"{user_id}:{thread_id}")
        if not name:
            meta = self.get_worktree_meta(user_id, thread_id)
            name = agent_name(meta.repo_name, meta.task_title) if meta else ""
        name = " ".join(name.split())[:126]
        return name or None

    @staticmethod
    def topic_env(user_id: int, thread_id: int | None) -> dict[str, str]:
        """Environment for a topic's new window: which topic it serves."""
        if thread_id is None:
            return {}
        return {TOPIC_ENV: f"{user_id}:{thread_id}"}

    def _note_topic_sessions(self) -> None:
        """Put every bound tmux topic's current session first in its history.

        Runs on each save, so the record is as fresh as state.json itself and
        stays as it was once the window is gone. Docker bindings revive
        through their own offer and are left out.
        """
        for user_id, thread_id, wid in self.iter_thread_bindings():
            if self._is_docker_binding(wid):
                continue
            state = self.window_states.get(wid)
            if not state or not state.session_id:
                continue
            key = f"{user_id}:{thread_id}"
            history = self.topic_sessions.get(key, [])
            if history[:1] != [state.session_id]:
                rest = [s for s in history if s != state.session_id]
                self.topic_sessions[key] = [state.session_id, *rest][
                    :TOPIC_SESSIONS_MAX
                ]

    def _sync_docker_roles(self) -> None:
        """Hand each docker agent the roles of the topics it serves.

        A container's SessionStart hook can't read state.json, so the roles
        of the topics bound to an agent (its main session and ➕ siblings)
        go into DOCKER_ROLES_FILE beside its session map — the directory its
        container already mounts — as the text the host hook would say
        (hook.role_context). Written only on change, readable (0644) because
        the container may run as another user. A container sees only its own
        agents' roles; the bot never reads the file back.
        """
        if not config.docker_agents_enabled:
            return
        from .hook import role_context

        if not self._docker_roles_written:
            # First look: a file a past run left (a role since removed with
            # its topic) is rewritten too, not just the ones with roles now.
            for agent in config.docker_agents:
                path = agent.session_map_path.parent / DOCKER_ROLES_FILE
                self._docker_roles_written[path] = None
        wanted: dict[Path, dict[str, Any]] = {}
        for user_id, thread_id, binding in self.iter_thread_bindings():
            if not self._is_docker_binding(binding):
                continue
            target = self.resolve_docker_target(binding)
            if target is None:
                continue
            path = target.agent.session_map_path.parent / DOCKER_ROLES_FILE
            entries = wanted.setdefault(path, {})
            role = self.topic_roles.get(f"{user_id}:{thread_id}")
            if role is not None:
                entries[binding] = {
                    "context": role_context(role),
                    "resume_only": not role,
                }
        for path in set(wanted) | set(self._docker_roles_written):
            data = wanted.get(path, {})
            if self._docker_roles_written.get(path) == data:
                continue
            self._docker_roles_written[path] = data
            # An agent whose topics never had a role gets no file at all.
            if data or path.exists():
                schedule_async_json_write(path, data, mode=0o644)

    def get_topic_sessions(self, user_id: int, thread_id: int | None) -> list[str]:
        """The conversations this topic has run, newest first (topic_sessions)."""
        if thread_id is None:
            return []
        return list(self.topic_sessions.get(f"{user_id}:{thread_id}", []))

    def sessions_of_other_topics(self, user_id: int, thread_id: int | None) -> set[str]:
        """Every session another topic has run: not this topic's to offer."""
        mine = f"{user_id}:{thread_id}"
        return {
            sid
            for key, ids in self.topic_sessions.items()
            if key != mine
            for sid in ids
        }

    def get_topic_role(self, user_id: int, thread_id: int | None) -> str:
        """This topic's standing instructions (/role), or ""."""
        if thread_id is None:
            return ""
        return self.topic_roles.get(f"{user_id}:{thread_id}", "")

    def set_topic_role(self, user_id: int, thread_id: int, text: str) -> None:
        """Set this topic's standing instructions; empty text removes them.

        A removed role stays as "" rather than going: a conversation that had
        it still carries it, and the hook tells such a resumed conversation
        it no longer applies (hook._emit_agent_brief).
        """
        key = f"{user_id}:{thread_id}"
        text = text.strip()
        if self.topic_roles.get(key) == text or (
            not text and key not in self.topic_roles
        ):
            return
        self.topic_roles[key] = text
        self._save_state()

    def forget_topic_memory(self, user_id: int, thread_id: int) -> None:
        """Drop what only a still-existing topic needs: its role and session."""
        key = f"{user_id}:{thread_id}"
        dropped = self.topic_roles.pop(key, None) is not None
        dropped = self.topic_sessions.pop(key, None) is not None or dropped
        if dropped:
            self._save_state()

    def is_sub_agent_topic(self, user_id: int, thread_id: int | None) -> bool:
        """Was this topic's agent created as an extra beside another one?"""
        if thread_id is None:
            return False
        return f"{user_id}:{thread_id}" in self.sub_agent_topics

    def can_delete_agent(self, binding_value: str) -> bool:
        """True iff the panel may offer 🗑 (delete agent + its topic).

        Deletion is for agents kikubot itself created as EXTRAS beside an
        existing one — a ➕ sibling (docker sub-agent binding, or a tmux
        sibling flagged in ``sub_agent_topics``). A MAIN topic never gets the
        button: it holds the project's whole history, and one stray tap there
        would destroy both the session and the topic. Worktree topics are
        deletable too but through their own callback (`is_worktree_window` →
        CB_WT_DEL), which weighs unmerged git work first.
        """
        if self.is_docker_sub_agent(binding_value):
            return True
        for user_id, thread_id, wid in self.iter_thread_bindings():
            if wid == binding_value and self.is_sub_agent_topic(user_id, thread_id):
                return True
        return False

    def is_reaction_ack_enabled(self) -> bool:
        """Global: does the bot mark ingested user messages with 👀? (/react)."""
        return self.reaction_ack_enabled

    def toggle_reaction_ack(self) -> bool:
        """Flip the reaction-ack toggle. Returns the new state (True=on)."""
        self.reaction_ack_enabled = not self.reaction_ack_enabled
        self._save_state()
        return self.reaction_ack_enabled

    def toggle_table_style(self) -> str:
        """Flip table delivery between "rich" and "image" (/tables); persist.

        Returns the new style so the caller can confirm it to the user.
        """
        self.table_style = "image" if self.table_style == "rich" else "rich"
        self._save_state()
        return self.table_style

    def is_session_voice_aware(self, user_id: int, thread_id: int | None) -> bool:
        """True if voice is currently enabled for the topic OR this
        session was ever told about voice mode (Claude may still emit
        TTS audio tags by inertia after toggle-off or after an explicit
        off directive has been queued).

        Used to gate defensive tag stripping in the text send path —
        stripping runs only in topics where voice is, or was, relevant.
        """
        if self.is_voice_mode(user_id, thread_id):
            return True
        if thread_id is None:
            return False
        wid = self.get_window_for_thread(user_id, thread_id)
        if not wid:
            return False
        ws = self.window_states.get(wid)
        session_id = ws.session_id if ws else ""
        return bool(session_id) and session_id in self.voice_announced_sessions

    # --- Voice spend ledger (voice/safety.py; SpendLedger protocol) ---

    # The ledger lives in its own file, NOT state.json: every operation is a
    # read-modify-write under an exclusive flock, written synchronously
    # (fsync) before returning. That keeps ONE budget across processes (a
    # stale bot left running beside a new one shares it instead of getting
    # its own) and a crash right after reserve() can't lose the charge.
    # state.json's async writer offers neither. Any I/O error propagates —
    # out of tts_reserve that means the call is refused (fail closed).

    def _ledger_path(self) -> Path:
        return config.config_dir / "voice_ledger.json"

    def _with_ledger(self, op: Callable[[VoiceBudget], _T]) -> _T:
        path = self._ledger_path()
        lock_path = path.with_suffix(".lock")
        with open(lock_path, "a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
            else:
                # First run on the file: carry the legacy state.json ledger.
                data = self.voice_budget.to_dict()
            budget = VoiceBudget.from_dict(data, config.tts_daily_budget_usd)
            try:
                return op(budget)
            finally:
                # Also on SpendDenied — a breaker trip must be persisted.
                atomic_write_json(path, budget.to_dict())
                self.voice_budget = budget

    def tts_reserve(self, cost_usd: float, chars: int) -> Reservation:
        """Reserve a TTS attempt's worst-case cost; raises SpendDenied.

        On disk before the HTTP call goes out (see _with_ledger).
        """
        return self._with_ledger(lambda b: b.reserve(cost_usd, chars, time.time()))

    def tts_settle(
        self, reservation: Reservation, actual_usd: float | None, ok: bool
    ) -> None:
        """Close a reservation with the real cost / failure."""
        self._with_ledger(lambda b: b.settle(reservation, actual_usd, ok))

    def voice_budget_take_80pct_warning(self) -> bool:
        return self._with_ledger(lambda b: b.take_80pct_warning())

    def voice_budget_clear_trip(self) -> None:
        """User re-enabled voice: re-arm a tripped spend breaker."""
        self._with_ledger(lambda b: b.clear_trip())

    def voice_budget_disable_all(self) -> list[tuple[int, int]]:
        """Clear voice mode in every topic; return the disabled topics.

        Used when the daily budget is exhausted: stop further TTS calls
        immediately rather than wait for the user to /voice-off each
        topic. Caller iterates the returned list to post a per-topic
        "voice auto-disabled" notice. State persisted.
        """
        if not self.voice_mode_topics:
            return []
        disabled: list[tuple[int, int]] = []
        for key in list(self.voice_mode_topics):
            try:
                uid_str, tid_str = key.split(":", 1)
                disabled.append((int(uid_str), int(tid_str)))
            except (ValueError, IndexError):
                logger.warning("Skipping malformed voice_mode_topics key: %r", key)
        self.voice_mode_topics.clear()
        self._save_state()
        return disabled

    def consume_voice_directive(
        self, user_id: int, thread_id: int | None
    ) -> str | None:
        """Decide whether Claude needs a voice-mode state-change directive
        before the next user message, and mark the session as notified.

        Returns:
            "on"  — voice is enabled and this session hasn't been told yet
            "off" — voice is disabled but this session was previously told
                    it's on; Claude needs to know the mode changed
            None  — nothing to announce

        The session is anchored by session_id (not thread_id), so /clear
        — which produces a new session_id — automatically re-announces.
        """
        if thread_id is None:
            return None
        wid = self.get_window_for_thread(user_id, thread_id)
        if not wid:
            return None
        ws = self.window_states.get(wid)
        session_id = ws.session_id if ws else ""
        if not session_id:
            return None
        voice_on = self.is_voice_mode(user_id, thread_id)
        announced = session_id in self.voice_announced_sessions
        if voice_on and not announced:
            self.voice_announced_sessions.add(session_id)
            return "on"
        if not voice_on and announced:
            self.voice_announced_sessions.discard(session_id)
            return "off"
        return None

    async def wait_for_session_map_entry(
        self, window_id: str, timeout: float = 5.0, interval: float = 0.5
    ) -> bool:
        """Poll the relevant session_map until an entry for ``window_id`` appears.

        For tmux bindings (``@12``) polls ``~/.kikubot/session_map.json`` using
        key ``<tmux_session>:<window_id>``. For docker bindings
        (``docker:<agent>``) polls the agent's ``session_map_path`` using the
        binding value as the key (that's the format the container's hook
        writes).

        Returns True if an entry appeared within ``timeout``, else False.
        """
        logger.debug(
            "Waiting for session_map entry: window_id=%s, timeout=%.1f",
            window_id,
            timeout,
        )

        if self._is_docker_binding(window_id):
            target = self.resolve_docker_target(window_id)
            if not target:
                return False
            map_path = target.agent.session_map_path
            key = window_id
        else:
            map_path = config.session_map_file
            key = f"{config.tmux_session_name}:{window_id}"

        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            try:
                if map_path.exists():
                    # A container writes its map: regular files only (a FIFO
                    # would hold an executor thread per poll), and capped.
                    async with aiofiles.open(map_path, "r", opener=regular_opener) as f:
                        content = await f.read(MAX_SESSION_MAP_CHARS)
                    session_map = json.loads(content)
                    info = session_map.get(key, {})
                    if info.get("session_id"):
                        # Found — load into window_states immediately
                        logger.debug(
                            "session_map entry found for window_id %s", window_id
                        )
                        await self.load_session_map()
                        return True
            except (json.JSONDecodeError, OSError):
                pass
            await asyncio.sleep(interval)
        logger.warning(
            "Timed out waiting for session_map entry: window_id=%s", window_id
        )
        return False

    def _owns_map_key(self, agent_name: str, key: str) -> bool:
        """May ``agent_name``'s (untrusted, in-container) map write this key?

        Its own binding — and, of its sub-agents, only ones kikubot ALREADY
        knows. kikubot is the only thing that creates a sibling, so a sub key it
        has never heard of is either noise or a container inventing rows: left
        unfiltered it would grow ``window_states`` without bound (they are
        exempt from the stale sweep and persisted), keep dead sessions in the
        monitor's active set, and resurrect a sibling that was just torn down.
        """
        parsed = self.split_docker_binding(key)
        if parsed is None or parsed[0] != agent_name:
            return False
        if parsed[1] is None:
            return True  # the agent's own binding, always its to write
        return key in self.window_states or any(
            value == key for _, _, value in self.iter_thread_bindings()
        )

    def _session_id_taken_by_other(self, binding_key: str, session_id: str) -> bool:
        """Is this session_id already owned by a DIFFERENT binding?

        The guard against a container hook that hardcodes its agent name: a
        sub-agent's SessionStart then reports the sub's fresh session_id under
        the PARENT's key, which would silently re-point the parent topic at its
        child's transcript. One session_id belongs to one binding; a claim on
        another binding's id is dropped (the correct key still arrives from a
        hook that keys off ``AGENT_NAME``, which kikubot sets per sub-session).

        Host tmux bindings count as owners too: this runs only on keys read
        from a container's own file, so a container claiming a HOST agent's
        session id is never legitimate — and it would mirror that agent's
        output into the container's topic.
        """
        if not session_id:
            return False
        for other, state in self.window_states.items():
            if other == binding_key or state.session_id != session_id:
                continue
            logger.warning(
                "session_map: %s claims session %s already owned by %s — ignored "
                "(container hook should key off AGENT_NAME)",
                binding_key,
                session_id,
                other,
            )
            return True
        return False

    async def load_session_map(self) -> None:
        """Merge every session_map source into ``window_states``.

        Sources:
          - Main ``~/.kikubot/session_map.json`` keyed ``"<tmux_session>:<window_id>"``.
            Prefix is stripped to the tmux window id (``@12``).
          - Each active docker agent's ``session_map_path`` keyed
            ``"docker:<agent>"`` — or ``"docker:<agent>/<sub>"`` for a
            sub-agent — directly.

        Both kinds of keys land in ``window_states`` using the binding
        value (``@12`` or ``docker:assistant``) so downstream lookups are
        uniform. Also cleans up ``window_states`` entries that no longer
        appear in any session_map source, and refreshes display names.

        **Docker rows are never reaped here.** A container's hook typically
        rewrites its map file with a single key, so with sub-agents around any
        given read shows only whichever session started last — absence in that
        file says nothing about liveness. Their staleness is the tmux session's
        lifecycle (killed on topic close / teardown, which drops the row).
        """
        valid_wids: set[str] = set()
        changed = False
        any_source_readable = False
        any_source_corrupt = False
        prefix = f"{config.tmux_session_name}:"

        def _apply(binding_key: str, info: dict[str, Any]) -> bool:
            """Update window_states for one entry; return True if state changed."""
            new_sid = info.get("session_id", "")
            new_cwd = self._normalize_cwd(info.get("cwd", ""))
            new_wname = info.get("window_name", "")
            if not new_sid:
                return False
            if not is_valid_session_id(new_sid):
                # The id is interpolated into `<projects>/<cwd>/<id>.jsonl`, so
                # a value with path separators would read a transcript outside
                # the agent's own claude-home. The per-agent map is written
                # inside the container; treat its ids as input, not fact.
                logger.warning(
                    "session_map: %s has a malformed session_id %r — ignored",
                    binding_key,
                    new_sid[:64],
                )
                return False
            state = self.get_window_state(binding_key)
            mutated = False
            if state.session_id != new_sid or state.cwd != new_cwd:
                logger.info(
                    "Session map: %s updated sid=%s, cwd=%s",
                    binding_key,
                    new_sid,
                    new_cwd,
                )
                state.session_id = new_sid
                state.cwd = new_cwd
                mutated = True
            # Sub-agents keep the name kikubot gave them at creation. Their
            # window_name comes back from the container as the raw binding
            # ("assistant/notes" — whatever AGENT_NAME was set to), which is a
            # routing key, not a label the user should see in the panel.
            if new_wname and not self.is_docker_sub_agent(binding_key):
                state.window_name = new_wname
                if self.window_display_names.get(binding_key) != new_wname:
                    self.window_display_names[binding_key] = new_wname
                    mutated = True
            return mutated

        # Main (tmux) session_map
        if config.session_map_file.exists():
            try:
                async with aiofiles.open(config.session_map_file, "r") as f:
                    content = await f.read()
                session_map = json.loads(content)
                any_source_readable = True
            except (json.JSONDecodeError, OSError):
                # Existing but unreadable (mid-write, corrupt) — flag it so
                # the cleanup below is skipped this round.
                session_map = {}
                any_source_corrupt = True
            for key, info in session_map.items():
                if not key.startswith(prefix):
                    continue
                window_id = key[len(prefix) :]
                if not self._is_window_id(window_id):
                    continue
                valid_wids.add(window_id)
                if _apply(window_id, info):
                    changed = True

        # Per-agent (docker) session_maps
        for agent in config.active_docker_agents():
            path = agent.session_map_path
            if not path.exists():
                continue
            try:
                # Written inside the container: regular files only (a FIFO
                # would hold an executor thread per poll), and capped.
                async with aiofiles.open(path, "r", opener=regular_opener) as f:
                    content = await f.read(MAX_SESSION_MAP_CHARS)
                agent_map = json.loads(content)
                any_source_readable = True
            except (json.JSONDecodeError, OSError):
                any_source_corrupt = True
                continue
            for key, info in agent_map.items():
                # Only the agent's OWN binding keys (itself and its
                # sub-agents): the file is written inside the container
                # (untrusted), so accepting any docker:* key would let a
                # compromised agent overwrite another agent's window_state.
                if not self._owns_map_key(agent.name, key):
                    continue
                if self._session_id_taken_by_other(key, info.get("session_id", "")):
                    continue
                valid_wids.add(key)
                if _apply(key, info):
                    changed = True

        # Skip cleanup when no session_map source was readable (e.g. right
        # after kikubot boot but before the hook has fired) OR any existing
        # source failed to read/parse — a corrupt or mid-write file must
        # not wipe legitimate window_states; the next poll retries.
        if not any_source_readable or any_source_corrupt:
            if any_source_corrupt:
                logger.warning(
                    "session_map source unreadable — skipping window_states "
                    "cleanup this round"
                )
            return

        # Clean up window_states entries not in any session_map source.
        # Only session_map runtimes (Claude) are covered by this map; a window
        # of a hookless runtime (Codex — tracked by cwd→rollout matching, no
        # session_map at all) must not be reaped for being absent from a map
        # it never writes to — that would drop its runtime tag mid-session.
        # Its staleness is the tmux window's lifecycle (dead-window check).
        # Docker rows are exempt for the reason in the docstring.
        def _reapable(w: str) -> bool:
            if self._is_docker_binding(w):
                # Docker rows outlive map absence (see the docstring) — but not
                # their agent: one dropped from DOCKER_AGENTS would otherwise
                # keep its rows, and its session ids in the monitor, forever.
                parsed = self.split_docker_binding(w)
                return parsed is None or config.get_docker_agent(parsed[0]) is None
            return get_runtime(self.window_states[w].runtime).uses_session_map

        stale_wids = [
            w for w in self.window_states if w and w not in valid_wids and _reapable(w)
        ]
        for wid in stale_wids:
            logger.info("Removing stale window_state: %s", wid)
            del self.window_states[wid]
            changed = True

        if changed:
            self._save_state()

    # --- Window state management ---

    def get_window_state(self, window_id: str) -> WindowState:
        """Get or create window state."""
        if window_id not in self.window_states:
            self.window_states[window_id] = WindowState()
        return self.window_states[window_id]

    def window_runtime(self, binding_value: str) -> str:
        """Runtime name (``"claude"`` / ``"codex"``) of a bound window.

        Reads ``WindowState.runtime`` (default ``"claude"`` for legacy rows and
        docker bindings that never set it). The single point every transport-
        agnostic runtime dispatch keys on.
        """
        ws = self.window_states.get(binding_value)
        return getattr(ws, "runtime", None) or "claude"

    def save_state(self) -> None:
        """Public state-save entry point for collaborators outside this class
        (e.g. a runtime mutating WindowState it was handed). Same scheduled
        atomic write as the internal ``_save_state``."""
        self._save_state()

    def note_runtime_version(self, runtime: str, version: str) -> str | None:
        """Record a runtime CLI's current version; return the PREVIOUS one iff
        it changed (the self-update canary's trigger). First sighting and
        no-change both return None — only a real bump warrants the alert.
        """
        prev = self.runtime_versions.get(runtime)
        if prev == version:
            return None
        self.runtime_versions[runtime] = version
        self._save_state()
        return prev

    def tag_window_runtime(self, window_id: str, runtime: str, cwd: str) -> None:
        """Stamp a freshly created window with its runtime (and cwd if needed).

        The shared bootstrap step of every window-creation path (picker "new
        session"/resume, worktree provision, memory rebind). The runtime tag
        keeps load_session_map's stale-window sweep from reaping a non-
        session_map window; for runtimes WITHOUT a session_map hook the cwd is
        persisted too — it's how the monitor resolves their transcript
        (rollout ``session_meta.cwd`` matching).
        """
        rt = get_runtime(runtime)
        ws = self.get_window_state(window_id)
        changed = False
        if ws.runtime != rt.name:
            ws.runtime = rt.name
            changed = True
        if not rt.uses_session_map and cwd and ws.cwd != cwd:
            ws.cwd = cwd
            changed = True
        if changed:
            self._save_state()

    def docker_agent_for_dir(self, path: str) -> str | None:
        """Name of the docker agent whose workspace IS ``path`` (None if none).

        A host window started in a container agent's workspace is a second
        agent on the same files, outside the container's sandbox and unseen by
        it — it happened whenever a topic resolved to that folder by name or
        memory. Window-creation paths refuse the folder and point at /bind.
        """
        for agent in config.active_docker_agents():
            if same_dir(str(agent.workspace_host_path), path):
                return agent.name
        return None

    async def has_live_agent_on_cwd(self, runtime: str, cwd: str) -> bool:
        """True iff a LIVE tmux window of ``runtime`` already runs in ``cwd``.

        Guard for runtimes without a session_map (Codex): their transcript is
        resolved by cwd with "newest wins", so two live windows on one
        directory would cross-talk — both topics would mirror the same newest
        rollout. Creation paths refuse the second window instead. Dead
        window_states rows (window gone from tmux) don't count.
        """
        from .tmux_manager import tmux_manager

        for wid, ws in list(self.window_states.items()):
            if (getattr(ws, "runtime", None) or "claude") != runtime:
                continue
            # same_dir, not literal ==: transcript resolution matches cwds by
            # realpath (symlinked agent dirs), so the guard MUST use the same
            # equivalence — literal comparison would admit a second window on
            # the symlink's target path, and both topics would then mirror the
            # same session (the exact cross-talk this guard exists to refuse).
            if not ws.cwd or not same_dir(ws.cwd, cwd):
                continue
            if self._is_docker_binding(wid):
                continue
            if await tmux_manager.find_window_by_id(wid) is not None:
                return True
        return False

    def topic_owner(self, chat_id: int, thread_id: int, exclude: int) -> int | None:
        """Another user whose binding already serves topic ``(chat_id, thread_id)``.

        A topic runs ONE agent whoever writes in it, but bindings are keyed per
        user — so a second allowed user posting into a bound topic had no
        binding of their own, got the picker, and launched a second window
        (possibly ``--resume`` of the very session the first one runs): two
        processes on one JSONL, and every reply delivered twice — once per
        binding. ``handlers.effective_user`` acts as this owner instead.
        Thread ids are only unique within a chat, hence the chat match.
        """
        for uid, tid, _wid in self.iter_thread_bindings():
            if uid != exclude and tid == thread_id:
                if self.resolve_chat_id(uid, tid) == chat_id:
                    return uid
        return None

    async def live_window_for_session(self, session_id: str) -> str | None:
        """The LIVE tmux window already running ``session_id``, if any.

        Guard for every ``--resume`` launch: two Claude processes on one
        session both append to the same JSONL and both windows' bindings
        deliver it. Dead window_states rows (window gone from tmux) and docker
        bindings (not launched through these paths) don't count.
        """
        from .tmux_manager import tmux_manager

        for wid, ws in list(self.window_states.items()):
            if ws.session_id != session_id or self._is_docker_binding(wid):
                continue
            if await tmux_manager.find_window_by_id(wid) is not None:
                return wid
        return None

    def is_agent_working(self, binding_value: str, pane_text: str | None) -> bool:
        """True iff the bound agent is mid-turn — the runtime-aware busy check.

        Dispatches to the window's runtime (Claude's status line vs Codex's
        "(Ns • esc to interrupt)" counter), so every "don't barge" call site
        works for both without an ``if codex:`` branch. Empty pane → False.
        A screen that doesn't read busy still counts as busy while the turn
        events say a turn runs (turn_state.py): a form the parser doesn't
        know yet must not read as idle — the bot would type into a live turn.
        """
        if not pane_text:
            return False
        from . import screen_canary, turn_state
        from .terminal_parser import is_interactive_ui, screen_sample

        rt = get_runtime(self.window_runtime(binding_value))
        if rt.is_working(pane_text):
            screen_canary.clear_mismatch(binding_value)
            return True
        tracker = turn_state.tracker()
        busy = tracker.still_open(
            binding_value, screen_shows_end=rt.shows_turn_end(pane_text)
        )
        turn = tracker.turns.get(binding_value)
        if (
            busy
            and turn is not None
            and turn.is_open
            and turn.asking_since is None
            and not turn.compacting_since
            and not is_interactive_ui(pane_text)
        ):
            # The events say a turn runs; the screen draws it some way the
            # parser doesn't know. Busy wins, and the form gets reported.
            screen_canary.note_mismatch(
                binding_value, rt.name, screen_sample(pane_text)
            )
        else:
            screen_canary.clear_mismatch(binding_value)
        return busy

    def agent_has_queued_input(self, binding_value: str, pane_text: str | None) -> bool:
        """True iff the bound agent shows buffered, not-yet-ingested input.

        Runtime-aware analog of ``terminal_parser.has_queued_messages`` — drives
        reaction-ack timing (fire the 👀 when this flips False).
        """
        if not pane_text:
            return False
        return get_runtime(self.window_runtime(binding_value)).has_queued_input(
            pane_text
        )

    def agent_supports(self, binding_value: str, action: str) -> bool:
        """True iff the bound agent's runtime offers the given panel button.

        The single seam the agent-panel keyboard consults to gate a button by
        capability (see runtimes.AgentRuntime.panel_actions) — the panel shows
        only what the agent can actually do, no ``if codex:`` at the builder.
        """
        return get_runtime(self.window_runtime(binding_value)).supports_panel_action(
            action
        )

    def can_offer_worktree(self, binding_value: str) -> bool:
        """True iff the 🌳 (new worktree agent) button should show for a window.

        The topic must be able to fork a repo: it's already a worktree topic
        (base repo recorded) or its cwd is a git repo. A plain non-repo folder
        (e.g. a data-agent dir) has nothing to fork, so the button is hidden
        rather than erroring on tap. The agent CLI in the topic doesn't matter:
        the bot makes the worktree and branch itself, and the new topic picks
        its own CLI on its first message.
        """
        if self.is_worktree_window(binding_value):
            return True
        from .worktrees import is_git_repo

        ws = self.window_states.get(binding_value)
        return is_git_repo(Path(ws.cwd)) if ws and ws.cwd else False

    def can_offer_sibling(self, binding_value: str) -> bool:
        """True iff the ➕ (another agent beside this one) button should show.

        Docker: always — the sibling is a second tmux session in the same
        container, no repo or extra config needed.

        Tmux: only for runtimes tracked through a session_map (Claude). A
        hookless runtime (codex/grok) resolves its transcript by cwd, so two of
        its windows in one directory would mirror each other — the same
        cross-talk ``has_live_agent_on_cwd`` refuses at creation time. A window
        with no known cwd has nothing to clone.
        """
        if self._is_docker_binding(binding_value):
            return (
                config.docker_agents_enabled
                and self.resolve_docker_target(binding_value) is not None
            )
        if self.is_worktree_window(binding_value):
            # A worktree's teardown removes the directory itself, which would
            # strand a sibling running inside it (bound, so the orphan janitor
            # never reaps it). Fork another worktree with 🌳 instead.
            return False
        if not get_runtime(self.window_runtime(binding_value)).uses_session_map:
            return False
        ws = self.window_states.get(binding_value)
        return bool(ws and ws.cwd)

    def clear_window_session(self, window_id: str) -> None:
        """Clear session association for a window (e.g., after /clear command)."""
        state = self.get_window_state(window_id)
        state.session_id = ""
        self._save_state()
        logger.info("Cleared session for window_id %s", window_id)

    @staticmethod
    def _normalize_cwd(cwd: str) -> str:
        """Resolve symlinks so the same directory always has one canonical path.

        Without this, ~/agents/foo (symlink) and ~/mnt/remote/foo (realpath)
        would encode to two different project directories under
        ~/.claude/projects/, splitting session history.
        """
        if not cwd:
            return cwd
        try:
            return os.path.realpath(cwd)
        except (OSError, ValueError):
            return cwd

    @staticmethod
    def _encode_cwd(cwd: str) -> str:
        """Encode a cwd path to match Claude Code's project directory naming.

        Replaces all non-alphanumeric characters (except dash) with dashes.
        E.g. /home/user_name/Code/project -> -home-user-name-Code-project

        Resolves symlinks first so the encoding is stable across
        symlink/realpath variants of the same directory.
        """
        resolved = SessionManager._normalize_cwd(cwd)
        return re.sub(r"[^a-zA-Z0-9-]", "-", resolved)

    def resolve_agent_file_path(self, binding_value: str, raw_path: str) -> Path | None:
        """Resolve a ``(send file: <raw_path>)`` marker for the given binding.

        Rules:
          - Tmux binding (``@12``): pass through verbatim. Tmux agents live
            on the host, so the marker is already a host path.
          - Docker binding (``docker:<agent>``): strict whitelist — only
            container paths under ``/workspace/`` are accepted, and they
            map to ``<agent.workspace_host_path>/...`` on host. Any other
            container prefix (``/auth/``, ``/root/``, ``/etc/``, …) is
            rejected so a compromised or confused agent cannot exfiltrate
            secrets that happen to be bind-mounted in for internal use.
          - Docker binding with unknown agent: rejected.

        Returns None on rejection; the caller should log and skip.
        Returning a Path does not imply the file exists — the caller
        still does ``.is_file()``.
        """
        if self._is_docker_binding(binding_value):
            target = self.resolve_docker_target(binding_value)
            if not target:
                return None
            agent = target.agent
            prefix = "/workspace/"
            if raw_path == "/workspace":
                return agent.workspace_host_path
            if not raw_path.startswith(prefix):
                return None
            # Strip the /workspace/ prefix and defend against `..` traversal:
            # the relative component must not escape workspace_host_path.
            rel = raw_path[len(prefix) :]
            resolved = (agent.workspace_host_path / rel).resolve()
            try:
                resolved.relative_to(agent.workspace_host_path.resolve())
            except ValueError:
                return None
            return resolved
        return Path(raw_path)

    def _projects_root_for_binding(self, binding_value: str) -> Path:
        """Which ``.../projects`` dir holds JSONL for this binding.

        Tmux bindings use the host's Claude projects path. Docker
        bindings use the agent's bind-mounted claude-home (so kikubot
        reads JSONL that Claude wrote *inside* the container). Misconfigured
        docker bindings (flag off, unknown agent) silently fall back to
        the main path — reads will just miss, not blow up.
        """
        if self._is_docker_binding(binding_value):
            target = self.resolve_docker_target(binding_value)
            if target:
                # Sub-agents share the parent's claude-home mount — one
                # projects root per container, transcripts told apart by
                # session_id like any other Claude sessions.
                return target.agent.claude_home_host_path / "projects"
        return config.claude_projects_path

    def plans_dir_for_binding(self, binding_value: str) -> Path:
        """Where this binding's Claude Code writes its plan-mode files.

        Sibling of the ``projects`` dir: host tmux → ``~/.claude/plans`` (or the
        custom CLAUDE_CONFIG_DIR), docker → the agent's bind-mounted
        claude-home. Used by plan-text surfacing to resolve the basename parsed
        from the ExitPlanMode widget footer against a KNOWN directory — the
        pane never supplies a usable path (see handlers/plan_parser.py).
        """
        return self._projects_root_for_binding(binding_value).parent / "plans"

    def _build_session_file_path(
        self,
        session_id: str,
        cwd: str,
        projects_root: Path | None = None,
    ) -> Path | None:
        """Build the direct file path for a session from session_id and cwd.

        ``projects_root`` overrides the default ``config.claude_projects_path``
        — needed so docker-agent sessions (whose JSONL lives under the
        container's bind-mounted claude-home) resolve to the right file.
        """
        if not session_id or not cwd:
            return None
        encoded_cwd = self._encode_cwd(cwd)
        root = (
            projects_root if projects_root is not None else config.claude_projects_path
        )
        return root / encoded_cwd / f"{session_id}.jsonl"

    def _locate_session_file(
        self,
        session_id: str,
        cwd: str,
        projects_root: Path | None = None,
    ) -> Path | None:
        """Resolve a session's JSONL path (direct build + glob fallback).

        Path-only: no content read. Callers that need just the file (offset
        bumps, size checks) use this instead of the full parse in
        ``_get_session_direct``.
        """
        file_path = self._build_session_file_path(session_id, cwd, projects_root)
        if file_path and file_path.exists():
            return file_path
        glob_root = (
            projects_root if projects_root is not None else config.claude_projects_path
        )
        pattern = f"*/{session_id}.jsonl"
        matches = list(glob_root.glob(pattern))
        if matches:
            logger.debug("Found session via glob: %s", matches[0])
            return matches[0]
        return None

    def resolve_session_file_for_window(self, window_id: str) -> Path | None:
        """Path-only variant of resolve_session_for_window (no JSONL parse)."""
        state = self.get_window_state(window_id)
        if not state.session_id or not state.cwd:
            return None
        projects_root = self._projects_root_for_binding(window_id)
        return self._locate_session_file(state.session_id, state.cwd, projects_root)

    async def _get_session_direct(
        self,
        session_id: str,
        cwd: str,
        projects_root: Path | None = None,
    ) -> ClaudeSession | None:
        """Get a ClaudeSession directly from session_id and cwd (no scanning)."""
        file_path = self._locate_session_file(session_id, cwd, projects_root)
        if file_path is None:
            return None

        # Off the event loop: parsing even a few MB of tail is too long to
        # stall every other topic for.
        read = await asyncio.to_thread(_read_session_title, file_path)
        if read is None:
            return None
        summary, message_count = read

        return ClaudeSession(
            session_id=session_id,
            summary=summary,
            message_count=message_count,
            file_path=str(file_path),
        )

    # --- Directory session listing ---

    async def list_sessions_for_directory(
        self, cwd: str, projects_root: Path | None = None
    ) -> list[ClaudeSession]:
        """List existing Claude sessions for a directory.

        Encodes the cwd path to find the project directory under
        ~/.claude/projects/{encoded_cwd}/, globs *.jsonl files, and
        extracts summary info from each.

        ``projects_root`` overrides the host Claude home — that is how a
        docker binding is enumerated (its transcripts live in the
        container's bind-mounted claude-home, never under the host's).

        Returns a list sorted by mtime (most recent first), capped at 10.
        """
        encoded_cwd = self._encode_cwd(cwd)
        root = (
            projects_root if projects_root is not None else config.claude_projects_path
        )
        project_dir = root / encoded_cwd
        if not project_dir.is_dir():
            return []

        # Collect JSONL files sorted by mtime (newest first)
        jsonl_files = sorted(
            project_dir.glob("*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )

        # Skip sessions-index and cap at 10
        sessions: list[ClaudeSession] = []
        for f in jsonl_files:
            if f.stem == "sessions-index":
                continue
            # A JSONL filename becomes a `--resume <id>` typed into the shell;
            # skip anything not UUID-shaped so a crafted `<meta;chars>.jsonl`
            # can never reach the resume command. (audit HIGH#1)
            if not is_valid_session_id(f.stem):
                continue
            if len(sessions) >= 10:
                break
            session_id = f.stem
            session = await self._get_session_direct(session_id, cwd, projects_root)
            if session and session.message_count > 0:
                sessions.append(session)
        return sessions

    async def list_agent_sessions(self, binding_value: str) -> list[ClaudeSession]:
        """Resumable sessions of THIS binding's agent, whatever its transport.

        The transport-agnostic wrapper the revive flow picks from: a docker
        binding's conversations live in the container's bind-mounted
        claude-home (``_projects_root_for_binding``) under the cwd Claude
        reported there (``/workspace``), a tmux binding's under the host's.
        """
        state = self.window_states.get(binding_value)
        cwd = (state.cwd if state else "") or (
            "/workspace" if self._is_docker_binding(binding_value) else ""
        )
        if not cwd:
            return []
        return await self.list_sessions_for_directory(
            cwd, projects_root=self._projects_root_for_binding(binding_value)
        )

    def session_ids_of_other_bindings(self, binding_value: str) -> set[str]:
        """Session ids some OTHER binding is tracking right now.

        Container agents share one claude-home, so a sibling's session list is
        also the parent's and every other sibling's. Resuming a conversation
        another topic is holding would put two agents on one transcript (both
        topics then mirror the same JSONL), so the revive picker drops these.
        """
        return {
            wid_state.session_id
            for wid, wid_state in self.window_states.items()
            if wid != binding_value and wid_state.session_id
        }

    # --- Window → Session resolution ---

    async def resolve_session_for_window(self, window_id: str) -> ClaudeSession | None:
        """Resolve a binding (tmux window or docker agent) to its Claude session.

        Uses persisted session_id + cwd to construct the JSONL path directly.
        For docker bindings the lookup runs against the agent's bind-mounted
        claude-home so we read exactly what Claude wrote inside the container.
        Returns None if no session is associated.
        """
        state = self.get_window_state(window_id)

        if not state.session_id or not state.cwd:
            return None

        projects_root = self._projects_root_for_binding(window_id)
        session = await self._get_session_direct(
            state.session_id, state.cwd, projects_root
        )
        if session:
            return session

        # No JSONL yet. This is NOT necessarily stale: a freshly-launched
        # session (after «New»/restart) has no transcript file until its
        # first turn, yet the SessionStart hook already reported the id into
        # session_map. So this read path must stay pure — it returns None
        # (nothing to deliver yet) WITHOUT clearing session_id. Clearing here
        # used to ping-pong against load_session_map (which re-applies the id
        # every poll) and spam false "no longer exists" warnings, leaving the
        # bot unable to track the new session. Genuine stale cleanup belongs
        # to load_session_map's window_states sweep + the monitor's session
        # change detection, not to a resolver.
        logger.debug(
            "No transcript yet for window_id %s (sid=%s, cwd=%s) — "
            "fresh session or not-yet-written",
            window_id,
            state.session_id,
            state.cwd,
        )
        return None

    # --- User window offset management ---

    def update_user_window_offset(
        self, user_id: int, window_id: str, offset: int
    ) -> None:
        """Update the user's last read offset for a window."""
        if user_id not in self.user_window_offsets:
            self.user_window_offsets[user_id] = {}
        self.user_window_offsets[user_id][window_id] = offset
        self._save_state()

    def reset_all_user_offsets_for_window(self, window_id: str) -> None:
        """Reset all users' read offsets for a window (e.g. when session changes)."""
        changed = False
        for uid, offsets in self.user_window_offsets.items():
            if window_id in offsets:
                offsets[window_id] = 0
                changed = True
                logger.info(
                    "Reset user %d offset for window %s (session changed)",
                    uid,
                    window_id,
                )
        if changed:
            self._save_state()

    # --- Thread binding management ---

    def bind_thread(
        self, user_id: int, thread_id: int, window_id: str, window_name: str = ""
    ) -> None:
        """Bind a Telegram topic thread to a tmux window.

        Args:
            user_id: Telegram user ID
            thread_id: Telegram topic thread ID
            window_id: Tmux window ID (e.g. '@0')
            window_name: Display name for the window (optional)
        """
        if user_id not in self.thread_bindings:
            self.thread_bindings[user_id] = {}
        self.thread_bindings[user_id][thread_id] = window_id
        if window_name:
            self.window_display_names[window_id] = window_name
        self._save_state()
        display = window_name or self.get_display_name(window_id)
        logger.info(
            "Bound thread %d -> window_id %s (%s) for user %d",
            thread_id,
            window_id,
            display,
            user_id,
        )

    def record_thread_directory(
        self, user_id: int, thread_id: int, directory: str, runtime: str | None = None
    ) -> None:
        """Remember that ``thread_id`` resolved to ``directory`` (tmux dir).

        Keyed by the permanent thread_id, so a future message in the same
        topic can auto-rebind to the same folder regardless of the topic's
        current name. ``runtime`` (when given) is remembered alongside, so the
        rebind relaunches the same agent CLI. See ``thread_directory_memory``
        / ``thread_runtime_memory``.
        """
        if not directory:
            return
        changed = False
        if (
            self.thread_directory_memory.setdefault(user_id, {}).get(thread_id)
            != directory
        ):
            self.thread_directory_memory[user_id][thread_id] = directory
            changed = True
        if (
            runtime
            and self.thread_runtime_memory.setdefault(user_id, {}).get(thread_id)
            != runtime
        ):
            self.thread_runtime_memory[user_id][thread_id] = runtime
            changed = True
        if not changed:
            return  # no change — skip the state write
        self._save_state()
        logger.info(
            "Remembered topic directory: thread %d -> %s (runtime=%s, user %d)",
            thread_id,
            directory,
            runtime or "unchanged",
            user_id,
        )

    def get_remembered_directory(self, user_id: int, thread_id: int) -> str | None:
        """Return the last directory this topic was bound to, or None."""
        return self.thread_directory_memory.get(user_id, {}).get(thread_id)

    def forget_thread_runtime(self, user_id: int, thread_id: int) -> None:
        """Drop the topic's remembered runtime (the directory stays).

        Called when the user ENDS the session on purpose (/kill, the panel's
        «End session», closing the topic) — the next launch in that topic
        is a new session, so it must offer the agent picker again instead of
        silently relaunching the CLI that just ended. Never called on an
        involuntary unbind (window died, stale binding, deleted topic): a
        rebind after a tmux/container restart must still come back on the same
        runtime. See ``thread_runtime_memory`` / ``record_thread_directory``.
        """
        runtimes = self.thread_runtime_memory.get(user_id)
        if not runtimes or thread_id not in runtimes:
            return
        previous = runtimes.pop(thread_id)
        if not runtimes:
            del self.thread_runtime_memory[user_id]
        self._save_state()
        logger.info(
            "Forgot topic runtime: thread %d (was %s, user %d)",
            thread_id,
            previous,
            user_id,
        )

    def get_remembered_runtime(self, user_id: int, thread_id: int) -> str | None:
        """Runtime the topic last ran, or None if never recorded (pre-runtime
        state rows and never-bound topics). Callers decide the fallback
        (usually ``runtimes.default_runtime()``)."""
        return self.thread_runtime_memory.get(user_id, {}).get(thread_id)

    # --- Worktree-agent metadata (keyed by thread_id) ---

    def set_worktree_meta(
        self, user_id: int, thread_id: int, meta: WorktreeMeta
    ) -> None:
        """Record/replace the worktree metadata for a topic and persist."""
        self.worktree_meta.setdefault(user_id, {})[thread_id] = meta
        self._save_state()

    def get_worktree_meta(self, user_id: int, thread_id: int) -> WorktreeMeta | None:
        """Return the worktree metadata for a topic, or None for a plain topic."""
        return self.worktree_meta.get(user_id, {}).get(thread_id)

    def clear_worktree_meta(self, user_id: int, thread_id: int) -> None:
        """Drop the worktree metadata for a topic (final teardown step)."""
        metas = self.worktree_meta.get(user_id)
        if not metas or thread_id not in metas:
            return
        del metas[thread_id]
        if not metas:
            del self.worktree_meta[user_id]
        self._save_state()

    def mark_worktree_orphaned(self, user_id: int, thread_id: int) -> bool:
        """Flag a worktree as orphaned (topic gone, worktree survives on disk).

        Used by the headless purge path and the orphan-window janitor, which
        must never run destructive git. Returns True if an entry was flipped.
        """
        meta = self.get_worktree_meta(user_id, thread_id)
        if meta is None or meta.status == "orphaned":
            return False
        meta.status = "orphaned"
        self._save_state()
        return True

    def iter_worktree_meta(self) -> Iterator[tuple[int, int, WorktreeMeta]]:
        """Iterate all worktree metadata as (user_id, thread_id, meta)."""
        for user_id, metas in self.worktree_meta.items():
            for thread_id, meta in metas.items():
                yield user_id, thread_id, meta

    def is_worktree_window(self, window_id: str) -> bool:
        """True if the topic bound to ``window_id`` is a worktree agent.

        Reverse lookup (window → thread → meta) so the panel keyboard, which
        only has the window_id, can decide whether to show the 🗑 button.
        """
        for user_id, thread_id, wid in self.iter_thread_bindings():
            if wid == window_id and self.get_worktree_meta(user_id, thread_id):
                return True
        return False

    def reconcile_worktree_meta(self) -> int:
        """Drop worktree_meta rows whose worktree is gone AND thread is unbound.

        Run at startup (after stale-id resolution drops dead bindings) to sweep
        leftovers from manual teardown / lost state. A live agent (bound) or an
        on-disk worktree is never dropped. Returns the count removed.
        """
        dropped = 0
        for user_id in list(self.worktree_meta.keys()):
            for thread_id in list(self.worktree_meta[user_id].keys()):
                meta = self.worktree_meta[user_id][thread_id]
                bound = self.get_window_for_thread(user_id, thread_id) is not None
                if not bound and not Path(meta.path).exists():
                    del self.worktree_meta[user_id][thread_id]
                    dropped += 1
            if not self.worktree_meta[user_id]:
                del self.worktree_meta[user_id]
        if dropped:
            self._save_state()
            logger.info("Reconciled worktree_meta: dropped %d stale row(s)", dropped)
        return dropped

    def mark_worktree_orphaned_by_path(self, path: str) -> bool:
        """Flag the worktree at ``path`` orphaned (used by the window janitor,
        which only knows a window's cwd, not its thread). Returns True if flipped.
        """
        for metas in self.worktree_meta.values():
            for meta in metas.values():
                if meta.path == path and meta.status != "orphaned":
                    meta.status = "orphaned"
                    self._save_state()
                    return True
        return False

    def unbind_thread(self, user_id: int, thread_id: int) -> str | None:
        """Remove a thread binding. Returns the previously bound window_id, or None."""
        bindings = self.thread_bindings.get(user_id)
        if not bindings or thread_id not in bindings:
            return None
        window_id = bindings.pop(thread_id)
        if not bindings:
            del self.thread_bindings[user_id]
        self._save_state()
        logger.info(
            "Unbound thread %d (was %s) for user %d",
            thread_id,
            window_id,
            user_id,
        )
        return window_id

    def unbind_lost_window(self, user_id: int, thread_id: int) -> str | None:
        """Unbind a topic whose tmux window looks gone, remembering the window.

        For every unbind decided on "tmux doesn't show the window" rather than
        on a kill we did ourselves. Returns the previously bound window_id.
        """
        window_id = self.unbind_thread(user_id, thread_id)
        if window_id is not None and not self._is_docker_binding(window_id):
            self.lost_windows[window_id] = (
                user_id,
                thread_id,
                self.get_display_name(window_id),
                time.monotonic(),
            )
        return window_id

    def take_lost_window(
        self, window_id: str, window_name: str
    ) -> tuple[int, int] | None:
        """The topic a live window was unbound from as gone, if it can go back.

        Only within LOST_WINDOW_TTL, only under the same window name (tmux
        reuses ids after a server restart), and only while the topic is still
        unbound. One-shot: the record is dropped either way. Binding is the
        caller's (the orphan janitor checks the topic still exists first).
        """
        now = time.monotonic()
        for wid, (*_, lost_at) in list(self.lost_windows.items()):
            if now - lost_at > LOST_WINDOW_TTL:
                del self.lost_windows[wid]
        lost = self.lost_windows.pop(window_id, None)
        if lost is None:
            return None
        user_id, thread_id, name, _ = lost
        if name != window_name or self.get_window_for_thread(user_id, thread_id):
            return None
        return user_id, thread_id

    def topic_remembering_window(
        self, window_id: str, cwd: str
    ) -> tuple[int, int] | None:
        """The one unbound topic that remembers running this window's agent.

        For a live window no binding points at and no lost_windows record
        covers — its binding vanished without a trace (a restart between the
        unbind and the record, a lost state write). A topic keeps its folder
        and CLI memory on every involuntary unbind; a deliberate end drops the
        CLI (forget_thread_runtime) and kills the window itself. None unless
        exactly one unbound topic matches both.
        """
        ws = self.window_states.get(window_id)
        directory = ws.cwd if ws and ws.cwd else cwd
        runtime = self.window_runtime(window_id)
        matches = [
            (user_id, thread_id)
            for user_id, dirs in self.thread_directory_memory.items()
            for thread_id, remembered in dirs.items()
            if same_dir(remembered, directory)
            and self.get_remembered_runtime(user_id, thread_id) == runtime
            and self.get_window_for_thread(user_id, thread_id) is None
        ]
        return matches[0] if len(matches) == 1 else None

    def get_window_for_thread(self, user_id: int, thread_id: int) -> str | None:
        """Look up the window_id bound to a thread."""
        bindings = self.thread_bindings.get(user_id)
        if not bindings:
            return None
        return bindings.get(thread_id)

    def resolve_window_for_thread(
        self,
        user_id: int,
        thread_id: int | None,
    ) -> str | None:
        """Resolve the tmux window_id for a user's thread.

        Returns None if thread_id is None or the thread is not bound.
        """
        if thread_id is None:
            return None
        return self.get_window_for_thread(user_id, thread_id)

    def iter_thread_bindings(self) -> Iterator[tuple[int, int, str]]:
        """Iterate all thread bindings as (user_id, thread_id, window_id).

        Provides encapsulated access to thread_bindings without exposing
        the internal data structure directly.
        """
        for user_id, bindings in self.thread_bindings.items():
            for thread_id, window_id in bindings.items():
                yield user_id, thread_id, window_id

    async def find_users_for_session(
        self,
        session_id: str,
    ) -> list[tuple[int, str, int]]:
        """Find all users whose thread-bound window maps to the given session_id.

        Returns list of (user_id, window_id, thread_id) tuples.

        Pure in-memory compare against window_state.session_id — this runs
        for EVERY monitor event (dozens per tick on a tool-heavy turn), and
        the previous implementation re-parsed the whole JSONL per binding per
        event via resolve_session_for_window (O(file size), json.loads per
        line, in the event loop) only to compare a session_id it already had
        in memory. The file's existence needs no re-check either: the event
        being routed exists because the monitor just read that very JSONL.
        """
        result: list[tuple[int, str, int]] = []
        for user_id, thread_id, window_id in self.iter_thread_bindings():
            state = self.window_states.get(window_id)
            if state and state.session_id == session_id:
                result.append((user_id, window_id, thread_id))
        return result

    # --- Tmux helpers ---

    def send_lock(self, binding_value: str) -> asyncio.Lock:
        """Per-binding lock serializing multi-step pane writes.

        Sending text is chunked typing with awaits between chunks plus a
        separate Enter; without the lock, concurrent writers interleave
        inside one prompt and an Enter from one message submits half of
        another. Held by send_to_window/send_keys for the whole sequence;
        the restart handlers take it explicitly around /exit → relaunch
        so nothing types into the pane between the two.
        """
        lock = self._send_locks.get(binding_value)
        if lock is None:
            lock = asyncio.Lock()
            self._send_locks[binding_value] = lock
        return lock

    async def send_to_window(self, window_id: str, text: str) -> tuple[bool, str]:
        """Send text to a bound agent.

        ``window_id`` accepts either form stored in thread_bindings:
          - ``@<id>`` — legacy tmux window on the host.
          - ``docker:<agent>`` — Claude Code inside a docker container,
            reached via ``docker exec`` to the agent's tmux pane.

        Docker routing is gated by ``config.docker_agents_enabled`` — a
        stale ``docker:*`` binding with the flag off yields an explicit
        error rather than falling through to tmux (which would report
        a confusing "Window not found").
        """
        display = self.get_display_name(window_id)
        logger.debug(
            "send_to_window: window_id=%s (%s), text_len=%d",
            window_id,
            display,
            len(text),
        )

        async with self.send_lock(window_id):
            await self._settle_after_final(window_id)
            if self._is_docker_binding(window_id):
                if not config.docker_agents_enabled:
                    return False, "Docker agents disabled in config"
                agent_name = window_id[len(DOCKER_PREFIX) :]
                target = self.resolve_docker_target(window_id)
                if not target:
                    return False, f"Docker agent '{agent_name}' not configured"
                agent = target.agent
                if not await docker_driver.is_container_alive(agent.container):
                    return False, f"Container '{agent.container}' is not running"
                success = await docker_driver.send_keys(
                    agent.container, text, session=target.tmux_session
                )
                if not success:
                    return False, "Failed to send keys (docker)"
            else:
                try:
                    window = await tmux_manager.find_window_by_id(window_id)
                except TmuxReadError:
                    return False, TMUX_UNREADABLE
                if not window:
                    return False, "Window not found (may have been closed)"
                # The agent quit (crashed, a restart that didn't relaunch, the
                # dead-window reaper's grace): its pane is a shell now, and
                # text typed there would run as a command on the host.
                if not await tmux_manager.is_agent_running(window):
                    return False, AGENT_NOT_RUNNING
                if not await tmux_manager.send_keys(window.window_id, text):
                    return False, "Failed to send keys"
            # Its Enter can end the CLI (a message "/exit").
            self._final_key_at[window_id] = time.monotonic()
            if not await self._confirm_submitted(window_id, text):
                return False, UNSENT_IN_COMPOSER
            self.mark_generating(window_id)
            return True, f"Sent to {display}"

    async def send_keys(
        self,
        binding_value: str,
        keys: str,
        *,
        enter: bool = True,
        literal: bool = True,
    ) -> bool:
        """Raw key send to a bound agent. No side effects.

        Same routing as send_to_window but without mark_generating or
        user-facing status — meant for inline-keyboard key presses
        (arrows, Escape, Shift+Tab, etc.) that must not advance the
        generating state machine.

        Takes the same per-binding send lock as send_to_window: a nav
        key or typed answer landing mid-chunked-send is exactly the
        interleaving the lock exists to prevent. Single key presses
        hold it for one tmux round-trip — uncontended cost is nil.
        """
        final = enter or (not literal and keys in FINAL_KEYS)
        async with self.send_lock(binding_value):
            await self._settle_after_final(binding_value)
            ok = await self._send_keys_unlocked(
                binding_value, keys, enter=enter, literal=literal
            )
            if ok and final:
                self._final_key_at[binding_value] = time.monotonic()
            return ok

    async def send_key_tokens(
        self, binding_value: str, tokens: list[KeyToken], *, lock_wait: float = 2.0
    ) -> tuple[int, str | None]:
        """Send the inline ``keys`` query's checked tokens, in order.

        Returns ``(sent, error)``. Everything runs under one hold of the send
        lock, so nothing interleaves; a lock still held after ``lock_wait``
        (a long message being typed) answers ``busy`` rather than letting the
        inline answer time out. The agent must hold its terminal (else
        ``not-running``: keys would reach the shell), checked after the settle
        that follows a recent Enter/Ctrl-C and again right before the last
        key. Keys that would end the CLI are refused (``would-exit``): Esc on
        a gate that quits on cancel, a last Enter on a typed or highlighted
        exit command, a Ctrl-C/Ctrl-D the CLI asks for a second time to quit.
        A screen that can't be read refuses rather than sending blind. The
        keys before the last go in one tmux (or docker) call.
        """
        lock = self.send_lock(binding_value)
        try:
            await asyncio.wait_for(lock.acquire(), lock_wait)
        except TimeoutError:
            return 0, "busy"
        try:
            return await self._send_key_tokens_locked(binding_value, tokens)
        finally:
            lock.release()

    async def drive_keys(
        self,
        binding_value: str,
        script: Callable[[KeyDriver], Awaitable[_T]],
        *,
        lock_wait: float = 2.0,
    ) -> _T:
        """Run a read-then-press ``script`` with the pane to itself.

        For a sequence that must look at the screen between keys (answering
        an AskUserQuestion: check which question is up, press, check it
        moved on). The send lock is held for the whole script, so no message
        or other key lands in between; every ``press`` goes through the same
        guards as ``send_key_tokens``. Raises ``KeysError("busy")`` when the
        lock stays held past ``lock_wait``, ``KeysError("not-running")`` when
        there is no pane.
        """
        from .terminal_keys import KeysError
        from .terminal_parser import strip_escapes

        lock = self.send_lock(binding_value)
        try:
            await asyncio.wait_for(lock.acquire(), lock_wait)
        except TimeoutError as e:
            raise KeysError("busy") from e
        try:
            writer = await self._key_writer(binding_value)
            if writer is None:
                raise KeysError("not-running")

            async def capture() -> str | None:
                pane = await writer.capture()
                return strip_escapes(pane) if pane is not None else None

            async def press(tokens: list[KeyToken]) -> tuple[int, str | None]:
                return await self._send_key_tokens_locked(binding_value, tokens)

            return await script(KeyDriver(capture, press))
        finally:
            lock.release()

    async def _send_key_tokens_locked(
        self, binding_value: str, tokens: list[KeyToken]
    ) -> tuple[int, str | None]:
        writer = await self._key_writer(binding_value)
        if writer is None:
            return 0, "not-running"
        await self._settle_after_final(binding_value)
        if not await writer.running():
            return 0, "not-running"
        rt = get_runtime(self.window_runtime(binding_value))
        last = tokens[-1]
        final = not last.literal and last.key in (FINAL_KEYS | {CLEAR_KEY})
        body = tokens[:-1] if final else tokens
        if any(not t.literal and t.key == "Escape" for t in body):
            pane = await writer.capture()
            if pane is None:
                return 0, "unavailable"
            if rt.would_exit_on_escape(pane):
                return 0, "would-exit"
        if body and not await writer.send([(t.key, t.literal) for t in body]):
            return 0, "unavailable"
        sent = len(body)
        if not final:
            return sent, None
        if last.key == CLEAR_KEY:
            cleared = await self._clear_input_with(writer, rt)
            if cleared is None:
                return sent, "unsupported"
            return (sent + 1, None) if cleared else (sent, "unavailable")
        if any(t.literal for t in body):
            # Text and the Enter in one burst read as a paste: the Enter
            # becomes a newline instead of submitting.
            await asyncio.sleep(_TEXT_ENTER_GAP)
        pane = await writer.capture()
        if pane is None or not await writer.running():
            return sent, "unavailable" if pane is None else "not-running"
        exit_cmd = rt.exit_command().lower()
        typed_exit = any(
            t.literal and t.key.strip().lower().startswith(exit_cmd) for t in body
        )
        if (last.key in EXIT_KEYS and exit_armed(pane)) or (
            last.key not in EXIT_KEYS and (typed_exit or rt.would_exit_on_enter(pane))
        ):
            return sent, "would-exit"
        if not await writer.send([(last.key, False)]):
            return sent, "unavailable"
        self._final_key_at[binding_value] = time.monotonic()
        return sent + 1, None

    async def _settle_after_final(self, binding_value: str) -> None:
        """Wait out FINAL_SETTLE_SEC since this pane's last Enter/Ctrl-C/D."""
        last = self._final_key_at.get(binding_value)
        if last is not None:
            left = FINAL_SETTLE_SEC - (time.monotonic() - last)
            if left > 0:
                await asyncio.sleep(left)

    async def _key_writer(self, binding_value: str) -> _KeyWriter | None:
        """The pane to type into, resolved once; None if there is none."""
        if self._is_docker_binding(binding_value):
            target = (
                self.resolve_docker_target(binding_value)
                if config.docker_agents_enabled
                else None
            )
            if target is None:
                return None
            container, session = target.agent.container, target.tmux_session

            async def d_send(items: list[tuple[str, bool]]) -> bool:
                return await docker_driver.send_key_batch(container, items, session)

            async def d_capture() -> str | None:
                return await docker_driver.capture_pane(
                    container, with_ansi=True, session=session
                )

            async def d_running() -> bool:
                return await self.docker_agent_running(binding_value)

            return _KeyWriter(d_send, d_capture, d_running)
        try:
            window = await tmux_manager.find_window_by_id(binding_value)
        except TmuxReadError:
            return None
        if window is None:
            return None
        wid = window.window_id

        async def t_send(items: list[tuple[str, bool]]) -> bool:
            return await tmux_manager.send_key_batch(wid, items)

        async def t_capture() -> str | None:
            return await tmux_manager.capture_pane(wid, with_ansi=True)

        async def t_running() -> bool:
            return await tmux_manager.is_agent_running(window)

        return _KeyWriter(t_send, t_capture, t_running)

    async def clear_input(self, binding_value: str) -> bool | None:
        """Empty the agent's input box without touching a running turn.

        The caller holds the send lock. True once the box reads empty, False
        if it couldn't be emptied or read, None when the CLI's box can't be
        read or has no known way to clear (the caller then must not act as if
        it were empty).
        """
        writer = await self._key_writer(binding_value)
        if writer is None:
            return False
        rt = get_runtime(self.window_runtime(binding_value))
        return await self._clear_input_with(writer, rt)

    async def _clear_input_with(
        self, writer: _KeyWriter, rt: AgentRuntime
    ) -> bool | None:
        for _ in range(CLEAR_PASSES):
            pane = await writer.capture()
            if pane is None:
                return False
            typed = rt.typed_input(pane)
            if typed is None:
                return None
            if not typed:
                return True
            keys = rt.clear_input_pass(pane)
            if not keys or not await writer.send([(k, False) for k in keys]):
                return None if not keys else False
            await asyncio.sleep(_CLEAR_REDRAW_SEC)
        pane = await writer.capture()
        return pane is not None and rt.typed_input(pane) == ""

    async def _send_keys_unlocked(
        self, binding_value: str, keys: str, *, enter: bool, literal: bool
    ) -> bool:
        """``send_keys`` for a caller already holding the binding's send lock."""
        if self._is_docker_binding(binding_value):
            if not config.docker_agents_enabled:
                return False
            target = self.resolve_docker_target(binding_value)
            if not target:
                return False
            if not await docker_driver.is_container_alive(target.agent.container):
                return False
            return await docker_driver.send_keys(
                target.agent.container,
                keys,
                enter=enter,
                literal=literal,
                session=target.tmux_session,
            )
        try:
            window = await tmux_manager.find_window_by_id(binding_value)
        except TmuxReadError:
            return False
        if not window:
            return False
        return await tmux_manager.send_keys(
            window.window_id, keys, enter=enter, literal=literal
        )

    async def _confirm_submitted(self, binding_value: str, text: str) -> bool:
        """Make sure the Enter after typed ``text`` really submitted it.

        The typed-then-Enter send is blind, and an Enter can be swallowed —
        a long multi-line message was once left sitting in Claude Code's input
        box (2.1.283), and the next message stacked onto it. So re-read the
        pane: while the composer still holds our text, press Enter again, up
        to SUBMIT_RETRIES times. False = still unsent — the caller reports a
        failure instead of a silent "sent". Runtimes that can't read their
        composer (``unsent_in_composer`` → False) pass straight through.
        """
        rt = get_runtime(self.window_runtime(binding_value))
        for attempt in range(SUBMIT_RETRIES + 1):
            await asyncio.sleep(SUBMIT_CHECK_DELAY)
            pane = await self.capture_pane(binding_value)
            if not pane or not rt.unsent_in_composer(pane, text):
                return True
            if attempt == SUBMIT_RETRIES:
                break
            logger.warning(
                "Text still in the input box of %s after Enter — pressing Enter "
                "again (retry %d/%d)",
                binding_value,
                attempt + 1,
                SUBMIT_RETRIES,
            )
            await self._send_keys_unlocked(
                binding_value, "Enter", enter=False, literal=False
            )
        logger.error(
            "Text left unsent in the input box of %s after %d Enter retries",
            binding_value,
            SUBMIT_RETRIES,
        )
        return False

    async def send_composer_image(
        self, binding_value: str, image_path: str, caption: str = ""
    ) -> bool:
        """Deliver an image to a runtime with NATIVE composer input (Codex).

        Types the image PATH into the composer — codex auto-converts a recognized
        image path to ``[Image #N]`` after a brief IDLE (no keypress), a CLIENT-
        side read that works even when the path is outside the sandbox's workspace
        (the failure mode of the plain ``(image attached: <path>)`` text marker).
        Then appends the caption and submits with a SINGLE Enter, so image +
        caption land as ONE turn.

        Enter must NOT be pressed to "attach" — in codex an Enter SUBMITS the
        composer, so a premature Enter sends ``[Image #N]`` alone and the caption
        becomes a second, separate turn (verified live: the bug this fixes). The
        attach is idle-triggered; we WAIT for the ``[Image #N]`` token to appear,
        then type the caption, then Enter once.

        Multi-step pane write held under ONE ``send_lock`` (calling the transport
        primitives directly; the wrapper ``send_keys`` would re-lock). Codex is
        host-tmux only; returns False for a docker binding or a missing window.
        """
        # Codex's idle auto-convert is ~2-3s; poll up to ~6s, break on the token.
        _POLL_TRIES, _POLL_INTERVAL = 30, 0.2
        token = (
            get_runtime(self.window_runtime(binding_value)).composer_image_token
            or "[Image #"
        )
        async with self.send_lock(binding_value):
            try:
                window = await tmux_manager.find_window_by_id(binding_value)
            except TmuxReadError:
                return False
            if not window:
                return False
            wid = window.window_id
            # 1. Type the path (NO Enter — an Enter here would submit the image
            #    alone before the caption is typed).
            if not await tmux_manager.send_keys(
                wid, image_path, enter=False, literal=True
            ):
                return False
            # 2. Wait for codex's idle auto-convert: the raw path in the composer
            #    turns into the [Image #N] attach token on its own.
            for _ in range(_POLL_TRIES):
                await asyncio.sleep(_POLL_INTERVAL)
                pane = await tmux_manager.capture_pane(wid)
                if pane and token in "\n".join(pane.splitlines()[-8:]):
                    break
            else:
                logger.warning(
                    "send_composer_image: %s never showed %r (idle auto-convert "
                    "didn't fire) — submitting anyway",
                    binding_value,
                    token,
                )
            # 3. Append the caption AFTER the attach token, then submit with ONE
            #    Enter so [Image #N] + caption go as a single turn.
            if caption:
                await tmux_manager.send_keys(
                    wid, " " + caption, enter=False, literal=True
                )
            ok = await tmux_manager.send_keys(wid, "Enter", enter=False, literal=False)
            if ok:
                self.mark_generating(binding_value)
            return ok

    async def capture_pane(
        self,
        binding_value: str,
        *,
        with_ansi: bool = False,
        scrollback_lines: int = 0,
    ) -> str | None:
        """Capture the bound agent's pane (tmux window or docker container)."""
        if self._is_docker_binding(binding_value):
            if not config.docker_agents_enabled:
                return None
            target = self.resolve_docker_target(binding_value)
            if not target:
                return None
            if not await docker_driver.is_container_alive(target.agent.container):
                return None
            return await docker_driver.capture_pane(
                target.agent.container,
                with_ansi=with_ansi,
                scrollback_lines=scrollback_lines,
                session=target.tmux_session,
            )
        try:
            window = await tmux_manager.find_window_by_id(binding_value)
        except TmuxReadError:
            return None
        if not window:
            return None
        return await tmux_manager.capture_pane(
            window.window_id,
            with_ansi=with_ansi,
            scrollback_lines=scrollback_lines,
        )

    async def capture_screen(
        self, binding_value: str, *, back: int = 0
    ) -> PaneScreen | None:
        """The bound agent's pane with cursor and size (inline ``screen``).

        One tmux (or docker exec) call and no lookup first: a client polls it
        every second, and a capture of a window or session that's gone just
        fails, which is the answer.
        """
        if self._is_docker_binding(binding_value):
            if not config.docker_agents_enabled:
                return None
            target = self.resolve_docker_target(binding_value)
            if not target:
                return None
            return await docker_driver.capture_screen(
                target.agent.container, back=back, session=target.tmux_session
            )
        if not self._is_window_id(binding_value):
            return None
        return await tmux_manager.capture_screen(binding_value, back=back)

    async def kill_agent(self, binding_value: str) -> bool:
        """Kill the bound agent.

        Tmux binding → kill the tmux window (the Claude process dies with it).
        Docker binding → kill that binding's in-container tmux session (the
        entrypoint's `claude`, or a sub-agent's `claude-<slug>`); the container
        itself stays up so /restart can re-spawn the session.
        Returns True on success or if the target is already dead.
        """
        if self._is_docker_binding(binding_value):
            if not config.docker_agents_enabled:
                return False
            target = self.resolve_docker_target(binding_value)
            if not target:
                return False
            if not await docker_driver.is_container_alive(target.agent.container):
                return True
            return await docker_driver.kill_session(
                target.agent.container, session=target.tmux_session
            )
        try:
            window = await tmux_manager.find_window_by_id(binding_value)
        except TmuxReadError:
            return False  # unknown, so not "already gone"
        if not window:
            return True
        return await tmux_manager.kill_window(window.window_id)

    # --- Docker agent lifecycle (main binding + sub-agents) ---

    async def start_docker_agent(
        self,
        binding_value: str,
        *,
        resume_session_id: str | None = None,
        new_session_id: str | None = None,
        cwd: str = "/workspace",
    ) -> bool:
        """(Re)launch the Claude process for a docker binding in its own session.

        The one launcher for both the panel's restart and sub-agent
        provisioning, so the two can't drift on the details that matter:
        which tmux session is targeted, and the per-session ``AGENT_NAME``
        that makes a container hook write THIS binding's session_map key
        instead of the parent's.
        """
        target = self.resolve_docker_target(binding_value)
        if not target or not config.docker_agents_enabled:
            return False
        if not await docker_driver.is_container_alive(target.agent.container):
            return False
        started = await docker_driver.start_session(
            target.agent.container,
            cwd=cwd,
            resume_session_id=resume_session_id,
            new_session_id=new_session_id,
            session=target.tmux_session,
            env={AGENT_NAME_ENV: binding_value[len(DOCKER_PREFIX) :]},
        )
        if started and binding_value in self.stopped_docker_agents:
            self.stopped_docker_agents.discard(binding_value)
            self._save_state()
        if started and new_session_id and not resume_session_id:
            # We chose the id, so record it now instead of waiting on the
            # container's hook — the whole point of pinning: a sub-agent stays
            # trackable even where the hook writes a hardcoded parent key.
            state = self.get_window_state(binding_value)
            state.session_id = new_session_id
            state.cwd = self._normalize_cwd(cwd)
            self._save_state()
        return started

    async def stop_docker_agent(self, binding_value: str) -> bool:
        """End a docker binding's agent on purpose — what the panel's ⏹ does.

        Kills its in-container tmux session and records the stop, so
        auto-resume leaves it down; the topic and its binding stay, and the
        next start (a message to the topic, 🔄) continues the conversation.
        The one path for every deliberate stop — the ⏹ button and the
        ``/stop`` endpoint an external idle-reaper calls. False if the kill
        failed (nothing is recorded then).
        """
        if not self._is_docker_binding(binding_value):
            return False
        if not await self.kill_agent(binding_value):
            return False
        self.mark_docker_agent_stopped(binding_value)
        return True

    def mark_docker_agent_stopped(self, binding_value: str) -> None:
        """Record a deliberate stop (⏹) so auto-resume leaves it down."""
        self._stopped_at[binding_value] = time.monotonic()
        if binding_value not in self.stopped_docker_agents:
            self.stopped_docker_agents.add(binding_value)
            self._save_state()

    def note_docker_agent_running(self, binding_value: str, seen_at: float) -> None:
        """Drop the stop mark of an agent seen running in a capture from ``seen_at``.

        A session the container (or someone by hand) started after a ⏹ never
        went through ``start_docker_agent``, so its mark stayed, and the next
        real death read as a deliberate stop: no revive, no notice. Only a
        capture begun after the mark counts; one in flight while ⏹ killed the
        session may still show it alive.
        """
        if binding_value not in self.stopped_docker_agents:
            return
        if self._stopped_at.get(binding_value, float("-inf")) >= seen_at:
            return
        self.stopped_docker_agents.discard(binding_value)
        self._stopped_at.pop(binding_value, None)
        self._save_state()
        logger.info("%s is running: its stop mark is cleared", binding_value)

    async def docker_agent_running(self, binding_value: str) -> bool:
        """True iff this docker binding's container AND tmux session are up.

        The session check is what makes a sub-agent's death visible: killing
        `claude-<slug>` leaves the container (and every sibling) running, so
        container liveness alone would report a dead agent as healthy.
        """
        target = self.resolve_docker_target(binding_value)
        if not target:
            return False
        if not await docker_driver.is_container_alive(target.agent.container):
            return False
        return await docker_driver.has_session(
            target.agent.container, session=target.tmux_session
        )

    async def taken_sub_slugs(self, agent_name: str) -> set[str]:
        """Slugs already in use for an agent — bound topics + live tmux sessions.

        Both halves matter: a slug whose topic was deleted may still have a
        running `claude-<slug>` in the container, and a freshly bound slug may
        not have its session up yet.
        """
        taken: set[str] = set()
        for key in self.window_states:
            parsed = self.split_docker_binding(key)
            if parsed and parsed[0] == agent_name and parsed[1]:
                taken.add(parsed[1])
        for _, _, value in self.iter_thread_bindings():
            parsed = self.split_docker_binding(value)
            if parsed and parsed[0] == agent_name and parsed[1]:
                taken.add(parsed[1])
        agent = config.get_docker_agent(agent_name)
        if agent is not None:
            for name in await docker_driver.list_sessions(agent.container):
                if name.startswith(SUB_SESSION_PREFIX):
                    taken.add(name[len(SUB_SESSION_PREFIX) :])
        return taken

    def forget_binding(self, binding_value: str) -> None:
        """Drop a binding's window_state + display name (teardown only).

        Docker rows survive session_map absence (see ``load_session_map``), so
        a torn-down sub-agent has to be removed explicitly — otherwise the
        monitor keeps polling a transcript nobody reads.
        """
        if self.window_states.pop(binding_value, None) is not None:
            self.window_display_names.pop(binding_value, None)
            self._save_state()
            logger.info("Forgot binding state: %s", binding_value)

    def docker_session_map(self) -> dict[str, str]:
        """``docker:<binding> → session_id`` for every tracked docker binding.

        The monitor's docker half of the merged session map. It reads
        ``window_states`` rather than the per-agent files directly because a
        container hook rewrites its file with one key: reading raw, a running
        sub-agent's write would look like "the parent's window disappeared"
        and the parent's session would be dropped from monitoring.
        """
        return {
            key: state.session_id
            for key, state in self.window_states.items()
            if state.session_id and self._is_docker_binding(key)
        }

    # --- Message history ---

    async def get_recent_messages(
        self,
        window_id: str,
        *,
        start_byte: int = 0,
        end_byte: int | None = None,
    ) -> tuple[list[dict], int]:
        """Get user/assistant messages for a window's session.

        Resolves window → transcript through the window's runtime (Claude:
        session_id+cwd JSONL under the projects tree; Codex: the cwd-matched
        rollout), then parses with that runtime's parser. Supports byte range
        filtering via start_byte/end_byte. Returns (messages, total_count).
        """
        runtime = get_runtime(self.window_runtime(window_id))
        file_path = await runtime.history_transcript(self, window_id)
        if not file_path or not file_path.exists():
            return [], 0

        # Read JSONL entries (optionally filtered by byte range). In bytes: a
        # start or an end inside a multibyte char must cost that one line, which
        # isn't whole JSON anyway, not raise UnicodeDecodeError for all of them.
        entries: list[dict] = []
        try:
            async with aiofiles.open(file_path, "rb", opener=regular_opener) as f:
                if start_byte > 0:
                    await f.seek(start_byte)

                while True:
                    # Check byte limit before reading
                    if end_byte is not None:
                        current_pos = await f.tell()
                        if current_pos >= end_byte:
                            break

                    raw = await f.readline()
                    if not raw:
                        break

                    line = raw.decode("utf-8", errors="replace")
                    data = TranscriptParser.parse_line(line)  # generic JSON line
                    if data:
                        entries.append(data)
        except OSError as e:
            logger.error("Error reading session file %s: %s", file_path, e)
            return [], 0

        parsed_entries, _ = runtime.parse_entries(entries, {})
        all_messages = [
            {
                "role": e.role,
                "text": e.text,
                "content_type": e.content_type,
                "timestamp": e.timestamp,
            }
            for e in parsed_entries
        ]

        return all_messages, len(all_messages)


session_manager = SessionManager()
