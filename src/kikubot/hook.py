"""Hook subcommand for Claude Code session tracking.

Called by Claude Code's SessionStart hook to maintain a window↔session
mapping in <KIKUBOT_DIR>/session_map.json, and to hand the starting session
kikubot's agent briefing (the `(send file: …)`, `(save link: …)` protocol) as SessionStart
context. On PreToolUse/PostToolUse of AskUserQuestion (registered only in the
--settings file of the bot's own windows) it keeps the pending question in
<KIKUBOT_DIR>/asks/<session_id>.json (see ask_state.py). With ``--turn``
(same file, ``TURN_EVENTS``, async) it appends the event to
<KIKUBOT_DIR>/agent_events.jsonl, which tells turn_state.py whether a turn
runs. Also provides `--install` to auto-configure the hook in Claude
Code's settings.json (honours CLAUDE_CONFIG_DIR, default ~/.claude).

This module must NOT import config.py (which requires TELEGRAM_BOT_TOKEN),
since hooks run inside tmux panes where bot env vars are not set.
Config directory resolution uses utils.kikubot_dir() (shared with config.py).

Key functions: hook_main() (CLI entry), _install_hook().
"""

import argparse
import fcntl
import functools
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path


from .procinfo import read_proc_stat

logger = logging.getLogger(__name__)

# Validate session_id looks like a UUID
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

# The hook command suffix for legacy (unquoted) entry detection
_HOOK_COMMAND_SUFFIX = "kikubot hook"

# Seconds Claude Code waits for the SessionStart hook before cancelling it.
# The hook prints the session's brief and the topic's /role only on exit, so a
# cancel loses both silently (the session_map write may still land). It
# normally takes ~0.3 s, but on a loaded Mac one took 12 s against the 5 s
# installed before: the session never learned its role.
SESSION_START_HOOK_TIMEOUT = 30

# Agent-directed briefing injected into every kikubot-owned Claude session as
# SessionStart context. It exists because the `(send file: …)` marker is
# kikubot's OWN protocol: nothing in Claude Code hints at it, so an agent asked
# for a file writes "I saved it to /tmp/report.html" and the user gets a
# sentence instead of a file — a failure that is silent on both ends. It also
# says how to write what the reader will copy: on a phone, selecting part of a
# message is fiddly, while one tap on inline code copies it whole. English
# and NOT run through i18n.py: agent-directed text, like the voice protocol.
_AGENT_BRIEF = """\
[kikubot] Your replies are relayed to a Telegram topic; the person reading them \
is on a phone.

Anything the reader will paste somewhere else as is — an address, a phone \
number, an email, a card, account, reservation or tracking number, a ready-made \
message to send — goes in inline code: in Telegram one tap on it copies it \
whole. Keep the label outside and one value per span (Address: `…`); a \
multi-line value goes in a code block. Not for links (in code they stop \
opening), text that is only read, or values inside a table (the chat shows a \
table as one block, and a tap copies all of it).

To DELIVER A FILE to that chat, put a marker in your reply text; kikubot \
uploads the file and strips the marker before showing the message, so write \
it on its own line and describe the file in normal prose around it:
- `(send file: <absolute path>)` — the file itself, as a Telegram document: \
uncompressed, original name, any type. For a file to keep, open elsewhere or \
forward (a report, an export, a full-resolution image).
- `(send photo: <absolute path>)` — an image to LOOK AT in the chat, shown \
inline like a phone photo (Telegram recompresses it). JPEG, PNG or WebP up \
to 10 MB; anything else arrives as a document instead. Consecutive photo \
markers arrive as one album.
Several markers in one reply send several files; one marker per file — pick \
the one that fits, never both for the same file. Naming a path without the \
marker ("saved it to /tmp/out.pdf") sends nothing.

To KEEP A LINK the reader will open again (a dashboard, an admin page, a site \
you published), write it on its own line as a marker instead of a plain link:
- `(save link: <url> | <title> | <short note>)` — the chat shows it as a link, \
and it stays in the project's list of links. The same url again updates it; \
the same title with a new url, from this topic, replaces the old one.
- `(drop link: <url>)` — takes one that no longer works out of the list.
Only addresses that stay valid: no temporary previews, no sign-in links, \
nothing with a password or token in it.

Put every marker, for a file or a link, in the final reply of your turn: what \
you write between tool calls may never reach the chat.

What breaks a file marker:
- A relative path, a `~` shortcut, or backticks/quotes around the path — the \
path is taken verbatim and must be absolute and readable by the kikubot process.
- A marker inside backticks or a code block — it is shown as text, not sent.
- A file deleted before the reply lands (write it somewhere durable, not a \
temp file you clean up in the same turn).
- Over 50 MB: that is Telegram's cap on a bot upload."""


def _kikubot_tmux_session_name() -> str:
    """The tmux session name whose windows kikubot actually monitors.

    Mirrors ``config.tmux_session_name`` (``TMUX_SESSION_NAME``, default
    ``kikubot``) without importing config.py — see the module docstring. The
    session_map read side filters on exactly this prefix, so it is also the
    right gate for the briefing: a hook firing in the operator's own tmux
    must not tell that Claude it can send files to Telegram.
    """
    return os.environ.get("TMUX_SESSION_NAME", "") or "kikubot"


# Header of a topic's /role text in the SessionStart context. Agent-directed,
# English, outside i18n (like _AGENT_BRIEF).
_ROLE_HEADER = (
    "[kikubot] Standing instructions for this Telegram topic, set by the user "
    "with /role. They hold for every session in this topic until the user "
    "changes them:"
)


# Said to a conversation that resumes (or compacts) after its topic's role
# was removed: the old role is still in its context.
_ROLE_REMOVED = (
    "[kikubot] This topic's standing instructions (/role) were removed by the "
    "user; any given earlier no longer apply."
)


def role_context(role: str) -> str:
    """What a session is told of its topic's role: the text under its header,
    or for a removed one ("") the note that it no longer applies — said only
    where the old text may linger (a resumed or compacted conversation).

    The bot hands docker agents the same text in a file (session.py,
    DOCKER_ROLES_FILE), so a container hook says what this one says.
    """
    return f"{_ROLE_HEADER}\n\n{role}" if role else _ROLE_REMOVED


def _topic_role(window_id: str) -> str | None:
    """The /role text of the topic this window serves; "" if it was removed,
    None if it never had one.

    Read from state.json (written atomically by the bot, so a read sees a
    whole file). The binding names the topic once it is saved — unless two
    name this window (a stale one after a tmux restart reused the id); a
    window still starting has none yet — its SessionStart fires before the
    bot binds it — so the topic it was created for (``TOPIC_ENV``) answers
    then. Any failure means no role: the hook must never break a session
    start.
    """
    from .utils import TOPIC_ENV, kikubot_dir

    try:
        state = json.loads((kikubot_dir() / "state.json").read_text())
        roles = state.get("topic_roles") or {}
        if not roles:
            return None
        bound = [
            f"{uid}:{tid}"
            for uid, binds in (state.get("thread_bindings") or {}).items()
            for tid, wid in (binds or {}).items()
            if wid == window_id
        ]
        key = bound[0] if len(bound) == 1 else os.environ.get(TOPIC_ENV, "")
        role = roles.get(key)
    except (OSError, ValueError, AttributeError, TypeError) as e:
        logger.warning("Topic role unreadable: %s", e)
        return None
    return role.strip() if isinstance(role, str) else None


def _emit_agent_brief(role: str | None = None, source: str = "") -> None:
    """Print the SessionStart context payload: `_AGENT_BRIEF` and the topic role.

    Claude Code merges ``hookSpecificOutput.additionalContext`` into the
    session's context; a version that fails to parse the JSON falls back to
    treating SessionStart stdout as context, so the briefing lands either
    way. Opt out of the briefing with ``KIKUBOT_AGENT_BRIEF=0`` (an operator
    who already documents the protocol in their own CLAUDE.md); a topic's
    role (/role) is the user's own words and is sent regardless. A removed
    role ("") is said to be removed only where an old one may linger: a
    resumed or compacted conversation (``source``), not a fresh one.
    """
    parts = []
    if os.environ.get("KIKUBOT_AGENT_BRIEF", "").strip().lower() not in (
        "0",
        "false",
        "no",
    ):
        parts.append(_AGENT_BRIEF)
    if role or (role == "" and source in ("resume", "compact")):
        parts.append(role_context(role))
    if not parts:
        return
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": "\n\n".join(parts),
                }
            },
            ensure_ascii=False,
        )
    )


_ASK_TOOL = "AskUserQuestion"
_ASK_EVENTS = frozenset({"PreToolUse", "PostToolUse"})

# The events turn_state.py reads to tell whether a turn runs, independent of
# how the screen draws it (probed live on Claude Code 2.1.353). Registered
# async in the bot's own --settings file only: they never hold the agent up,
# and a session the bot didn't start records nothing. Every event of a turn
# carries its prompt_id, which is what makes async ordering safe.
TURN_EVENTS = (
    "UserPromptSubmit",
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PermissionRequest",
    "Stop",
    "StopFailure",
    "Interrupt",
    "PreCompact",
    "PostCompact",
    "Notification",
    "SessionEnd",
)
TURN_EVENTS_FILE = "agent_events.jsonl"
# Payload field → its key in the record. Small strings only: tool input and
# output never reach the file.
_TURN_FIELDS = {
    "prompt_id": "pid",
    "tool_name": "tool",
    "tool_use_id": "tuid",
    "notification_type": "nt",
    "error": "err",
    "reason": "why",
    "source": "src",
    "trigger": "trig",
}
_TOOL_USE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def _note_ask(payload: dict, session_id: str, event: str) -> None:
    """Keep ``asks/<session>.json`` while the session's AskUserQuestion waits.

    PreToolUse writes the tool's input under its tool_use_id; PostToolUse
    (answered) removes it. Esc fires neither, which is why the bot shows a
    record only while the widget is on screen (ask_state.current_ask).
    Registered only in the --settings file the bot launches its windows with,
    matcher AskUserQuestion. Prints nothing: stdout from a PreToolUse hook is
    the hook's answer to Claude Code.
    """
    if payload.get("tool_name") != _ASK_TOOL:
        return
    tool_use_id = payload.get("tool_use_id")
    if not isinstance(tool_use_id, str) or not _TOOL_USE_ID_RE.match(tool_use_id):
        return
    from .utils import atomic_write_json, kikubot_dir

    path = kikubot_dir() / "asks" / f"{session_id}.json"
    try:
        if event == "PreToolUse":
            tool_input = payload.get("tool_input")
            questions = (
                tool_input.get("questions") if isinstance(tool_input, dict) else None
            )
            if not isinstance(questions, list):
                return
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write_json(
                path, {"id": tool_use_id, "questions": questions}, mode=0o600
            )
            return
        try:
            held = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(held, dict) and held.get("id") == tool_use_id:
            path.unlink(missing_ok=True)
    except OSError as e:
        logger.warning("Cannot update %s: %s", path, e)


def turn_hooks(command: str) -> dict:
    """The ``hooks`` block that records turn events, for a --settings file."""
    hook = {"type": "command", "command": f"{command} --turn", "async": True}
    return {event: [{"hooks": [dict(hook)]}] for event in TURN_EVENTS}


def _note_turn(payload: dict, session_id: str, event: str, ts: float) -> None:
    """Append one turn event of a pane in kikubot's tmux session.

    One short line per event, O_APPEND: lines from hooks running at once
    never interleave. ``ts`` is taken when the hook process starts.
    """
    pane_id = os.environ.get("TMUX_PANE", "")
    if not pane_id or event not in TURN_EVENTS:
        return
    try:
        out = subprocess.run(
            [
                "tmux",
                "display-message",
                "-t",
                pane_id,
                "-p",
                "#{session_name}:#{window_id}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return
    name, _, window_id = out.rpartition(":")
    if name != _kikubot_tmux_session_name() or not window_id.startswith("@"):
        return
    row: dict = {"ts": round(ts, 3), "w": window_id, "sid": session_id, "ev": event}
    for key, short in _TURN_FIELDS.items():
        value = payload.get(key)
        if isinstance(value, str) and 0 < len(value) <= 100:
            row[short] = value
    from .utils import kikubot_dir

    line = (json.dumps(row, separators=(",", ":")) + "\n").encode()
    try:
        fd = os.open(
            kikubot_dir() / TURN_EVENTS_FILE,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT,
            0o600,
        )
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError as e:
        logger.warning("Cannot record turn event %s: %s", event, e)


def ask_hooks(command: str) -> dict:
    """The ``hooks`` block that keeps the ask records, for a --settings file."""
    entry = [
        {
            "matcher": _ASK_TOOL,
            "hooks": [{"type": "command", "command": command, "timeout": 5}],
        }
    ]
    return {event: entry for event in sorted(_ASK_EVENTS)}


def _claude_settings_file() -> Path:
    """Resolve Claude Code's settings.json, honouring CLAUDE_CONFIG_DIR.

    Claude Code relocates its whole config dir (settings.json included) when
    CLAUDE_CONFIG_DIR is set; installing/checking the hook against a
    hardcoded ~/.claude would silently target a file that Claude never reads
    — and suppress every "hook missing" warning while replies fail to arrive.
    """
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "")
    base = Path(config_dir).expanduser() if config_dir else Path.home() / ".claude"
    return base / "settings.json"


def _claude_process_names() -> set[str]:
    """Kernel process names that mean "this is a Claude Code process".

    ``claude`` covers a plain binary or an npm shim. Claude Code's NATIVE
    installer, though, symlinks ``~/.local/bin/claude`` at
    ``…/versions/<version>`` — and a kernel process name comes from the
    RESOLVED executable, so those processes are called e.g. ``2.1.233``.
    Matching only ``claude`` there counts 0 ancestors on every host with a
    native install (Linux included) and silently disables the nested-claude
    guard below. Resolve and add the real name.

    And not just the CURRENT version: the native installer auto-updates the
    symlink while long-lived interactive sessions keep running the binary
    they started with. A pane's Claude named ``2.1.280`` next to a symlink now
    at ``2.1.283`` didn't count, so a ``claude -p`` it shelled out looked
    top-level and hijacked its session_map slot — the topic went silent. So
    every sibling in the versions dir counts.
    """
    names = {"claude"}
    resolved = shutil.which("claude")
    if resolved:
        real = os.path.realpath(resolved)
        names.add(os.path.basename(real))
        if os.path.basename(os.path.dirname(real)) == "versions":
            try:
                names.update(os.listdir(os.path.dirname(real)))
            except OSError:
                pass
    return names


def _proc_parent(proc_root: Path, pid: int) -> tuple[str, int] | None:
    """``(process name, ppid)`` from ``/proc/<pid>/stat`` — Linux."""
    entry = read_proc_stat(proc_root, pid)
    if entry is None or len(entry[1]) < 2:
        return None
    try:
        return entry[0], int(entry[1][1])
    except ValueError:
        return None


def _ps_parent(pid: int) -> tuple[str, int] | None:
    """``(process name, ppid)`` from ``ps`` — macOS/BSD, which have no /proc.

    ``ucomm``, not ``comm``: on macOS ``comm`` is the full command (Claude
    Code's pty helper shows up as ``claude bg-pty-host``) while ``ucomm`` is
    the kernel's process name — the same field Linux exposes as stat's comm
    and tmux exposes as ``pane_current_command``. Truncated to MAXCOMLEN,
    which is why the caller matches names, not paths.
    """
    try:
        result = subprocess.run(
            ["ps", "-o", "ppid=,ucomm=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    parts = result.stdout.strip().split(None, 1)
    if len(parts) < 2:
        return None
    try:
        return parts[1].strip(), int(parts[0])
    except ValueError:
        return None


def _count_claude_ancestors(
    proc_root: Path = Path("/proc"), start_pid: int | None = None
) -> int | None:
    """Number of Claude processes in a process's ancestor chain (incl. itself).

    ``None`` when the chain can't be read at all (see ``_ancestor_chain``).

    A SessionStart hook fired by the tmux pane's *own* interactive Claude has
    exactly one such ancestor: ``kikubot hook → [sh -c] → claude → pane-shell →
    tmux``. A hook fired by a **nested** ``claude`` — a ``claude -p`` shelled
    out from a Bash tool call, a subagent that runs ``claude``, ``! claude …``
    inside an interactive session — has two or more. Those must not overwrite
    the window↔session map: the moment the nested invocation exits, the map
    still points at its (now dead) session, so the pane's real Claude session
    goes unmonitored and the bound Telegram topic falls silent.
    """
    walk = _ancestor_chain(proc_root, start_pid)
    return None if walk is None else _claude_count(walk[0])


def _claude_count(chain: list[tuple[int, str]]) -> int:
    names = _claude_process_names()
    return sum(1 for _pid, name in chain if name in names)


def _ancestor_chain(
    proc_root: Path = Path("/proc"), start_pid: int | None = None
) -> tuple[list[tuple[int, str]], bool] | None:
    """``(pid, process name)`` of a process and its ancestors, nearest first,
    and whether the walk reached the top (``False``: an ancestor couldn't be
    read, so the chain is cut short).

    Returns ``None`` only when the chain can't be read at all (no ``/proc``
    AND no working ``ps``) — the checks built on it are then skipped.

    Two ways to walk the chain because ``/proc`` is Linux-only: reading it
    kept the guard free on the server while macOS got ``None`` — the guard
    silently OFF on the one platform whose users would never know to look.
    """
    if proc_root.is_dir():
        read_parent = functools.partial(_proc_parent, proc_root)
    else:
        read_parent = _ps_parent
    chain: list[tuple[int, str]] = []
    pid = os.getpid() if start_pid is None else start_pid
    seen: set[int] = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        entry = read_parent(pid)
        if entry is None:
            # Can't read even our OWN process — no usable mechanism here, so
            # say "unknown" rather than claim a count of 0 (which reads as
            # "not nested" and would let a nested claude clobber the map).
            # An ancestor: the chain so far, marked cut short.
            return (chain, False) if chain else None
        name, ppid = entry
        chain.append((pid, name))
        pid = ppid
    return chain, True


def _find_kikubot_path() -> str:
    """Find the full path to the kikubot executable.

    Priority:
    1. shutil.which("kikubot") - if kikubot is in PATH
    2. Same directory as the Python interpreter (for venv installs)
    """
    # Try PATH first
    kikubot_path = shutil.which("kikubot")
    if kikubot_path:
        return kikubot_path

    # Fall back to the directory containing the Python interpreter
    # This handles the case where kikubot is installed in a venv
    python_dir = Path(sys.executable).parent
    kikubot_in_venv = python_dir / "kikubot"
    if kikubot_in_venv.exists():
        return str(kikubot_in_venv)

    # Last resort: assume it will be in PATH
    return "kikubot"


def _is_kikubot_hook_command(cmd: str) -> bool:
    """Is this settings.json command string a kikubot SessionStart hook?

    Primary form is shell-quoted `<path-to-kikubot> hook` (what --install
    writes). The legacy suffix match keeps recognising old unquoted entries —
    including ones whose path contains a space (those split into 3+ tokens
    under shlex but still end with "/kikubot hook"), so --install can repair
    them instead of stacking a second entry.
    """
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return False
    if len(parts) == 2 and parts[1] == "hook" and Path(parts[0]).name == "kikubot":
        return True
    return cmd == _HOOK_COMMAND_SUFFIX or cmd.endswith("/" + _HOOK_COMMAND_SUFFIX)


def _find_hook_entry(settings: dict) -> dict | None:
    """Return the kikubot SessionStart hook dict from settings, or None.

    Matches quoted and legacy-unquoted command forms (see
    _is_kikubot_hook_command). Returned dict is the live object inside
    ``settings`` so callers can repair its ``command`` in place.
    """
    hooks = settings.get("hooks", {})
    session_start = hooks.get("SessionStart", [])

    for entry in session_start:
        if not isinstance(entry, dict):
            continue
        inner_hooks = entry.get("hooks", [])
        for h in inner_hooks:
            if not isinstance(h, dict):
                continue
            if _is_kikubot_hook_command(h.get("command", "")):
                return h
    return None


def _is_hook_installed(settings: dict) -> bool:
    """Check if kikubot hook is already installed in the settings."""
    return _find_hook_entry(settings) is not None


def _hook_command_runnable(command: str) -> bool:
    """Can the installed hook command actually execute?

    The command is ``<executable> hook`` (shell-quoted by --install). An
    absolute executable must exist on disk (the recorded path goes stale when
    the repo/venv is moved or renamed — the exact failure this check exists
    to catch); a bare name must resolve via PATH. A legacy *unquoted* path
    containing a space splits into 3+ tokens here and correctly reports
    not-runnable — the shell would split it the same way at execution time.
    A dead hook means session_map is never written and replies stop reaching
    chat, so err on the side of False.
    """
    try:
        parts = shlex.split(command)
    except ValueError:
        return False
    if len(parts) != 2 or parts[1] != "hook":
        return False
    executable = parts[0]
    if os.path.isabs(executable):
        return Path(executable).exists()
    return shutil.which(executable) is not None


def hook_installed_in_settings() -> bool:
    """True if a *runnable* kikubot SessionStart hook is in Claude's settings.json.

    Used by the bot as a first-run check: without the hook, session_map.json
    is never written and agent replies silently never reach the chat.
    Unreadable/absent settings count as "not installed", and so does an
    entry whose recorded executable no longer exists (repo/venv moved or
    renamed) — that hook is just as dead as a missing one.
    ``kikubot hook --install`` repairs a stale path in place.
    """
    try:
        settings = json.loads(_claude_settings_file().read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(settings, dict):
        return False
    entry = _find_hook_entry(settings)
    if entry is None:
        return False
    return _hook_command_runnable(entry.get("command", ""))


def _install_hook() -> int:
    """Install the kikubot hook into Claude's settings.json.

    Returns 0 on success, 1 on error.
    """
    settings_file = _claude_settings_file()
    settings_file.parent.mkdir(parents=True, exist_ok=True)

    # Read existing settings
    settings: dict = {}
    if settings_file.exists():
        try:
            settings = json.loads(settings_file.read_text())
        except (json.JSONDecodeError, OSError) as e:
            logger.error("Error reading %s: %s", settings_file, e)
            print(f"Error reading {settings_file}: {e}", file=sys.stderr)
            return 1

    # Find the full path to kikubot. shlex.quote so a path containing a space
    # (common on macOS: "My Projects", iCloud dirs) survives the shell that
    # Claude Code runs hook commands through — unquoted it would split at the
    # space, the hook would silently never fire, and replies would never
    # reach the chat. Paths without special characters are left untouched.
    kikubot_path = _find_kikubot_path()
    hook_command = f"{shlex.quote(kikubot_path)} hook"

    # Already installed? Healthy → done; stale executable path (repo/venv
    # moved or renamed since install) → repair the command in place instead
    # of reporting success on a dead hook.
    existing = _find_hook_entry(settings)
    if existing is not None:
        changed = False
        if not _hook_command_runnable(existing.get("command", "")):
            old_command = existing.get("command", "")
            existing["command"] = hook_command
            logger.info(
                "Repairing stale hook command: %r -> %r", old_command, hook_command
            )
            print(f"Repairing stale hook path: {old_command} -> {hook_command}")
            changed = True
        # An older install wrote a 5 s timeout; raise it (an absent key means
        # Claude Code's own, longer default — leave that alone).
        old_timeout = existing.get("timeout")
        if (
            isinstance(old_timeout, (int, float))
            and old_timeout < SESSION_START_HOOK_TIMEOUT
        ):
            existing["timeout"] = SESSION_START_HOOK_TIMEOUT
            print(
                f"Raising hook timeout: {old_timeout}s -> {SESSION_START_HOOK_TIMEOUT}s"
            )
            changed = True
        if not changed:
            logger.info("Hook already installed in %s", settings_file)
            print(f"Hook already installed in {settings_file}")
            return 0
    else:
        hook_config = {
            "type": "command",
            "command": hook_command,
            "timeout": SESSION_START_HOOK_TIMEOUT,
        }
        logger.info("Installing hook command: %s", hook_command)

        # Install the hook
        if "hooks" not in settings:
            settings["hooks"] = {}
        if "SessionStart" not in settings["hooks"]:
            settings["hooks"]["SessionStart"] = []

        settings["hooks"]["SessionStart"].append({"hooks": [hook_config]})

    # Write back
    try:
        settings_file.write_text(
            json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
        )
    except OSError as e:
        logger.error("Error writing %s: %s", settings_file, e)
        print(f"Error writing {settings_file}: {e}", file=sys.stderr)
        return 1

    logger.info("Hook installed successfully in %s", settings_file)
    print(f"Hook installed successfully in {settings_file}")
    return 0


def _uninstall_hook() -> int:
    """Remove the kikubot hook from Claude's settings.json.

    Without this, deleting a tried-out kikubot checkout leaves a global
    SessionStart hook pointing at a dead binary — every future Claude Code
    session on the machine (kikubot-related or not) runs a failing command.

    Returns 0 on success (including "nothing to remove"), 1 on error.
    """
    settings_file = _claude_settings_file()
    try:
        settings = json.loads(settings_file.read_text())
    except FileNotFoundError:
        print("Hook is not installed (no settings file) — nothing to remove.")
        return 0
    except (OSError, json.JSONDecodeError) as e:
        print(f"Error reading {settings_file}: {e}", file=sys.stderr)
        return 1
    if not isinstance(settings, dict):
        print(f"Error: {settings_file} is not a JSON object", file=sys.stderr)
        return 1

    session_start = settings.get("hooks", {}).get("SessionStart", [])
    removed = 0
    kept_entries = []
    for entry in session_start:
        if not isinstance(entry, dict):
            kept_entries.append(entry)
            continue
        inner = entry.get("hooks", [])
        kept_hooks = [
            h
            for h in inner
            if not (
                isinstance(h, dict) and _is_kikubot_hook_command(h.get("command", ""))
            )
        ]
        removed += len(inner) - len(kept_hooks)
        if kept_hooks or set(entry.keys()) - {"hooks"}:
            kept_entries.append({**entry, "hooks": kept_hooks})

    if not removed:
        print("Hook is not installed — nothing to remove.")
        return 0

    settings["hooks"]["SessionStart"] = kept_entries
    if not kept_entries:
        del settings["hooks"]["SessionStart"]
        if not settings["hooks"]:
            del settings["hooks"]

    try:
        settings_file.write_text(
            json.dumps(settings, indent=2, ensure_ascii=False) + "\n"
        )
    except OSError as e:
        print(f"Error writing {settings_file}: {e}", file=sys.stderr)
        return 1
    print(f"Removed kikubot hook from {settings_file}")
    return 0


def _preload_dotenv_for_install() -> None:
    """Best-effort .env preload for the --install CLI path.

    Mirrors config._preload_dotenv (local .env first, then $KIKUBOT_DIR/.env,
    no override of real env vars) without importing config.py, which this
    module must not do.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - dotenv is a hard dep of the bot
        return
    from .utils import kikubot_dir

    local_env = Path(".env")
    if local_env.is_file():
        load_dotenv(local_env)
    global_env = kikubot_dir() / ".env"
    if global_env.is_file():
        load_dotenv(global_env)


def hook_main() -> None:
    """Process a Claude Code hook event from stdin, or (un)install the hook."""
    started = time.time()  # before anything slow: it orders the turn events
    # Configure logging for the hook subprocess (main.py logging doesn't apply
    # here). Default WARNING, not DEBUG: once installed the hook fires on
    # EVERY Claude session on the machine, and per-event debug chatter would
    # pollute Claude Code's hook stderr. KIKUBOT_LOG_LEVEL opts into more.
    level_name = os.environ.get("KIKUBOT_LOG_LEVEL", "WARNING").upper()
    level = getattr(logging, level_name, None)
    if not isinstance(level, int):
        level = logging.WARNING
    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        level=level,
        stream=sys.stderr,
    )

    parser = argparse.ArgumentParser(
        prog="kikubot hook",
        description="Claude Code session tracking hook",
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help="Install the hook into Claude Code's settings.json",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="Remove the hook from Claude Code's settings.json",
    )
    parser.add_argument("--turn", action="store_true", help=argparse.SUPPRESS)
    # Parse only known args to avoid conflicts with stdin JSON
    args, _ = parser.parse_known_args(sys.argv[2:])

    if args.install or args.uninstall:
        # `kikubot hook --(un)install` dispatches before config.py's dotenv
        # preload ever runs, so honour a CLAUDE_CONFIG_DIR (or KIKUBOT_DIR)
        # that lives only in .env. dotenv+utils only — this module must not
        # import config.py (see module docstring).
        _preload_dotenv_for_install()
    if args.install and args.uninstall:
        print("Pick one: --install or --uninstall", file=sys.stderr)
        sys.exit(2)
    if args.install:
        logger.info("Hook install requested")
        sys.exit(_install_hook())
    if args.uninstall:
        logger.info("Hook uninstall requested")
        sys.exit(_uninstall_hook())

    # Normal hook processing: read JSON from stdin
    logger.debug("Processing hook event from stdin")
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError) as e:
        logger.warning("Failed to parse stdin JSON: %s", e)
        return

    session_id = payload.get("session_id", "")
    cwd = payload.get("cwd", "")
    event = payload.get("hook_event_name", "")

    if not session_id or not event:
        logger.debug("Empty session_id or event, ignoring")
        return

    # Validate session_id format
    if not _UUID_RE.match(session_id):
        logger.warning("Invalid session_id format: %s", session_id)
        return

    if args.turn:
        _note_turn(payload, session_id, event, started)
        return

    if event in _ASK_EVENTS:
        _note_ask(payload, session_id, event)
        return

    # Validate cwd is an absolute path (if provided)
    if cwd and not os.path.isabs(cwd):
        logger.warning("cwd is not absolute: %s", cwd)
        return

    if event != "SessionStart":
        logger.debug("Ignoring non-SessionStart event: %s", event)
        return

    # A nested `claude` (e.g. `claude -p` shelled out from a Bash tool call,
    # a subagent, `! claude …`) inherits TMUX_PANE and would otherwise clobber
    # the pane's session_map entry — leaving the real session unmonitored once
    # the nested one exits. Only the pane's top-level Claude owns the slot.
    walk = _ancestor_chain()
    claude_ancestors = None if walk is None else _claude_count(walk[0])
    if claude_ancestors is not None and claude_ancestors > 1:
        logger.info(
            "Nested claude invocation (%d claude ancestors); not updating "
            "session_map for session %s",
            claude_ancestors,
            session_id,
        )
        return

    # Get tmux session:window key for the pane running this hook.
    # TMUX_PANE is set by tmux for every process inside a pane.
    pane_id = os.environ.get("TMUX_PANE", "")
    if not pane_id:
        logger.warning("TMUX_PANE not set, cannot determine window")
        return

    result = subprocess.run(
        [
            "tmux",
            "display-message",
            "-t",
            pane_id,
            "-p",
            "#{session_name}:#{window_id}:#{pane_pid}:#{window_name}",
        ],
        capture_output=True,
        text=True,
    )
    raw_output = result.stdout.strip()
    # Expected format: "session_name:@id:pane_pid:window_name" (a window name
    # may hold ':', a tmux session name can't)
    parts = raw_output.split(":", 3)
    if len(parts) < 4 or not parts[2].isdigit():
        logger.warning(
            "Failed to parse session:window_id:pane_pid:window_name from tmux "
            "(pane=%s, output=%s)",
            pane_id,
            raw_output,
        )
        return
    tmux_session_name, window_id, pane_pid, window_name = parts

    # A `claude -p` under a process that left the pane's tree — `(cmd &)`,
    # nohup, setsid: its parent exits and init adopts it — has no pane Claude
    # above it, so it counts ONE claude (itself) and passes the check above.
    # It still carries TMUX_PANE, and each such run took the window's map slot:
    # the topic stayed silent while its agent kept answering. The pane's own
    # Claude always descends from the pane's process. Only a walk that reached
    # the top proves it doesn't: one cut short (`ps` timing out on a loaded
    # Mac) would silence the real session instead.
    if (
        walk is not None
        and walk[1]
        and claude_ancestors == 1
        and int(pane_pid) not in {pid for pid, _name in walk[0]}
    ):
        logger.info(
            "claude outside pane %s's process tree; not updating session_map "
            "for session %s",
            pane_id,
            session_id,
        )
        return
    # Key uses window_id for uniqueness
    session_window_key = f"{tmux_session_name}:{window_id}"

    logger.debug(
        "tmux key=%s, window_name=%s, session_id=%s, cwd=%s",
        session_window_key,
        window_name,
        session_id,
        cwd,
    )

    # Read-modify-write with file locking to prevent concurrent hook races
    from .utils import kikubot_dir

    map_file = kikubot_dir() / "session_map.json"
    map_file.parent.mkdir(parents=True, exist_ok=True)

    lock_path = map_file.with_suffix(".lock")
    try:
        with open(lock_path, "w") as lock_f:
            fcntl.flock(lock_f, fcntl.LOCK_EX)
            logger.debug("Acquired lock on %s", lock_path)
            try:
                session_map: dict[str, dict[str, str]] = {}
                if map_file.exists():
                    try:
                        session_map = json.loads(map_file.read_text())
                    except (json.JSONDecodeError, OSError):
                        logger.warning(
                            "Failed to read existing session_map, starting fresh"
                        )

                session_map[session_window_key] = {
                    "session_id": session_id,
                    "cwd": cwd,
                    "window_name": window_name,
                }

                # Clean up old-format key ("session:window_name") if it exists.
                # Previous versions keyed by window_name instead of window_id.
                old_key = f"{tmux_session_name}:{window_name}"
                if old_key != session_window_key and old_key in session_map:
                    del session_map[old_key]
                    logger.info("Removed old-format session_map key: %s", old_key)

                from .utils import atomic_write_json

                atomic_write_json(map_file, session_map)
                logger.info(
                    "Updated session_map: %s -> session_id=%s, cwd=%s",
                    session_window_key,
                    session_id,
                    cwd,
                )
            finally:
                fcntl.flock(lock_f, fcntl.LOCK_UN)
    except OSError as e:
        logger.error("Failed to write session_map: %s", e)

    # Teach this session kikubot's own protocol (see _AGENT_BRIEF). Gated on the
    # tmux session name for the same reason the read side is: only windows
    # under kikubot's session are relayed to Telegram, and briefing the
    # operator's personal Claude would make it emit markers nobody reads.
    # Runs last on purpose — printing to stdout must not preempt the
    # session_map write, which is what makes replies arrive at all.
    if tmux_session_name == _kikubot_tmux_session_name():
        _emit_agent_brief(_topic_role(window_id), str(payload.get("source", "")))
