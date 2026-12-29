"""Application configuration — reads env vars and exposes a singleton.

Loads TELEGRAM_BOT_TOKEN, ALLOWED_USERS, tmux/Claude paths, and
monitoring intervals from environment variables (with .env support).
.env loading priority: local .env (cwd) > $KIKUBOT_DIR/.env (default ~/.kikubot).
The module-level `config` instance is imported by nearly every other module.

Key class: Config (singleton instantiated as `config`).
"""

import logging
import math
import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from . import plugins as _plugins
from .utils import kikubot_dir

logger = logging.getLogger(__name__)

# Env vars that must not leak to child processes (e.g. Claude Code via tmux)
SENSITIVE_ENV_VARS = {
    "TELEGRAM_BOT_TOKEN",
    "ALLOWED_USERS",
    "OPENAI_API_KEY",
    "DEEPGRAM_API_KEY",
    "ELEVENLABS_API_KEY",
    "GEMINI_API_KEY",
    "KIKUBOT_INJECT_TOKEN",
}


@dataclass(frozen=True)
class DockerAgentConfig:
    """Config for a Claude Code agent running inside a Docker container.

    Alongside the default tmux-window agents, kikubot can route a topic to
    an isolated container. Everything a tmux agent uses (JSONL transcripts,
    session_map, workspace files) lives on host paths bind-mounted into the
    container; kikubot reads/writes them via these fields.

    Attributes:
        name: Short agent name matched against the "docker:<name>" binding
            prefix and used as the topic handle.
        container: Docker container name for `docker exec`.
        workspace_host_path: Host path bind-mounted as /workspace in the
            container. Used to resolve `(send file: /workspace/...)` markers.
        claude_home_host_path: Host path bind-mounted as /home/<user>/.claude
            in the container. Under this, projects/*.jsonl holds session logs
            the monitor reads.
        ipc_dir: Host path bind-mounted as /ipc in the container. Holds
            browser-live.json + current.png written by the live daemon.
        session_map_path: Host path of the per-agent session_map.json written
            by the container's SessionStart hook. Merged by the session
            monitor alongside the main session_map.
        vnc_url: Optional URL the live-dashboard renders as a "📺 VNC"
            button under each screenshot. Typically ``vnc://<host>:5900``
            so a tap on iOS hands off to RealVNC Viewer. ``None`` → no button.
        host_account: The container's Claude Code is signed in to the same
            account as the host, so the host's usage limits are its limits
            too (the agent status card shows them). Off by default: a
            container is assumed to have its own login.
    """

    name: str
    container: str
    workspace_host_path: Path
    claude_home_host_path: Path
    ipc_dir: Path
    session_map_path: Path
    vnc_url: str | None = None
    host_account: bool = False


@dataclass(frozen=True)
class InjectConfig:
    """Config for the ``/inject`` endpoint — fire-and-forget task injection.

    An optional local-only endpoint (a **unix socket**, not TCP) that types
    a task into an agent's pane *as a prompt* — a hook for local automation
    (a shortcut or script that hands work to a running agent one-way; the
    agent's reply goes back to the user in Telegram as usual).

    Why unix socket + token + sanitizer (the security model):

    - The socket lives at ``socket_path`` (mode ``0660`` under a ``0700``
      parent dir) — reachable only by the same local user, not from docker
      containers or other uids.
    - ``token`` (``KIKUBOT_INJECT_TOKEN``) is required in the ``X-Inject-Token``
      header; an empty token disables the whole endpoint (server doesn't
      start).
    - ``allowed_agents`` (``KIKUBOT_INJECT_AGENTS``)
      gates which agents may be targeted — an unlisted agent is 403.

    The leading-``!`` RCE shield (a leading ``!`` would drop Claude Code's
    TUI into bash command-mode = host shell) lives in
    ``inject.core.sanitize_inject_text``, not here — it applies to every
    payload regardless of config.
    """

    token: str
    socket_path: Path
    allowed_agents: frozenset[str]

    def is_enabled(self) -> bool:
        """True iff the endpoint should run (token is set)."""
        return bool(self.token)


def _parse_inject_config(env: Mapping[str, str], home: Path) -> InjectConfig:
    """Build an ``InjectConfig`` from an env mapping.

    Pure (no ``os.environ`` access) so tests can feed a synthetic mapping.
    Empty/missing ``KIKUBOT_INJECT_TOKEN`` yields ``is_enabled() == False``.
    The default socket path is ``~/.kikubot/run/inject.sock``; override with
    ``KIKUBOT_INJECT_SOCKET`` (e.g. when ``KIKUBOT_DIR`` is non-default).
    """
    raw_agents = env.get("KIKUBOT_INJECT_AGENTS", "assistant")
    agents = frozenset(a.strip() for a in raw_agents.split(",") if a.strip())
    if not agents:
        agents = frozenset({"assistant"})
    return InjectConfig(
        token=env.get("KIKUBOT_INJECT_TOKEN", "").strip(),
        socket_path=Path(
            env.get(
                "KIKUBOT_INJECT_SOCKET",
                str(home / ".kikubot" / "run" / "inject.sock"),
            )
        ).expanduser(),
        allowed_agents=agents,
    )


def _parse_docker_agents(env: Mapping[str, str], home: Path) -> list[DockerAgentConfig]:
    """Parse docker-agent definitions from an env mapping.

    ``DOCKER_AGENTS`` is a comma-separated list of agent names. Every
    per-agent path defaults to a standard location derived from the
    name — the common layout requires zero extra env vars:

      container    = <name>
      workspace    = ~/agents/<name>
      claude_home  = ~/.local/share/<name>/claude-home
      ipc          = ~/.local/share/<name>/ipc
      session_map  = ~/.local/share/<name>/hostmap/session-map.json

    The session map sits in its own ``hostmap/`` directory so the container
    can bind-mount that DIRECTORY rather than the file. A file bind-mount is
    pinned to the inode: any host-side write that replaces the file (atomic
    tmp+rename, an editor, a backup restore) leaves the container writing
    into an orphaned inode while kikubot reads a frozen copy — a healthy-looking
    container whose agent silently stops delivering. Was
    ``~/.local/share/<name>/session-map.json`` before 2026-08-16; deployments
    on the old layout must set ``DOCKER_AGENT_<NAME>_SESSION_MAP`` explicitly.

    Any of these can still be overridden per-agent via
    ``DOCKER_AGENT_<NAME>_{CONTAINER,WORKSPACE,CLAUDE_HOME,IPC,SESSION_MAP}``
    for odd layouts. The overrides are optional; pre-convention ``.env``
    files with all five set are also respected.

    Optional ``DOCKER_AGENT_<NAME>_VNC_URL`` adds a "📺 VNC" button under
    every live-dashboard frame for that agent. No default — unset means
    no button. ``DOCKER_AGENT_<NAME>_HOST_ACCOUNT=true`` says the container
    is signed in to the host's Claude account (see ``host_account``).

    Factored out of ``Config._load_docker_agents`` so tests can exercise
    it without booting the full Config (which requires a telegram token).
    Returns ``[]`` when ``DOCKER_AGENTS`` is unset or empty.
    """
    raw = env.get("DOCKER_AGENTS", "").strip()
    if not raw:
        return []
    agents: list[DockerAgentConfig] = []
    for name in (n.strip() for n in raw.split(",")):
        if not name:
            continue
        key = name.upper().replace("-", "_")
        container = env.get(f"DOCKER_AGENT_{key}_CONTAINER") or name
        workspace = env.get(f"DOCKER_AGENT_{key}_WORKSPACE") or str(
            home / "agents" / name
        )
        claude_home = env.get(f"DOCKER_AGENT_{key}_CLAUDE_HOME") or str(
            home / ".local" / "share" / name / "claude-home"
        )
        ipc = env.get(f"DOCKER_AGENT_{key}_IPC") or str(
            home / ".local" / "share" / name / "ipc"
        )
        session_map = env.get(f"DOCKER_AGENT_{key}_SESSION_MAP") or str(
            home / ".local" / "share" / name / "hostmap" / "session-map.json"
        )
        vnc_url = env.get(f"DOCKER_AGENT_{key}_VNC_URL", "").strip() or None
        host_account = (
            env.get(f"DOCKER_AGENT_{key}_HOST_ACCOUNT", "").strip().lower() == "true"
        )
        agents.append(
            DockerAgentConfig(
                name=name,
                container=container,
                workspace_host_path=Path(workspace).expanduser(),
                claude_home_host_path=Path(claude_home).expanduser(),
                ipc_dir=Path(ipc).expanduser(),
                session_map_path=Path(session_map).expanduser(),
                vnc_url=vnc_url,
                host_account=host_account,
            )
        )
    return agents


# Ceiling on TTS_DAILY_BUDGET_USD. The budget is the only thing bounding TTS
# spend per day, so a value that disables the comparison (nan, inf, 1e9) or a
# typo'd extra zero must not pass silently.
_TTS_BUDGET_MAX_USD = 50.0
_TTS_BUDGET_DEFAULT_USD = 1.0


def _parse_tts_budget(raw: str) -> float:
    """TTS_DAILY_BUDGET_USD → a finite value in [0, _TTS_BUDGET_MAX_USD].

    Unset → default. Unparseable / non-finite / negative → default with an
    ERROR. Above the ceiling → clamped to it with an ERROR. 0 is valid: it
    refuses every TTS call (a kill switch).
    """
    raw = raw.strip()
    if not raw:
        return _TTS_BUDGET_DEFAULT_USD
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        logger.error(
            "TTS_DAILY_BUDGET_USD=%r is not a usable amount; using $%.2f",
            raw,
            _TTS_BUDGET_DEFAULT_USD,
        )
        return _TTS_BUDGET_DEFAULT_USD
    if value > _TTS_BUDGET_MAX_USD:
        logger.error(
            "TTS_DAILY_BUDGET_USD=%r is above the $%.0f ceiling; clamped",
            raw,
            _TTS_BUDGET_MAX_USD,
        )
        return _TTS_BUDGET_MAX_USD
    return value


class Config:
    """Application configuration loaded from environment variables."""

    def __init__(self) -> None:
        self.config_dir = kikubot_dir()
        self.config_dir.mkdir(parents=True, exist_ok=True)

        # Load .env: local (cwd) takes priority over config_dir
        # load_dotenv default override=False means first-loaded wins
        local_env = Path(".env")
        global_env = self.config_dir / ".env"
        if local_env.is_file():
            load_dotenv(local_env)
            logger.debug("Loaded env from %s", local_env.resolve())
        if global_env.is_file():
            load_dotenv(global_env)
            logger.debug("Loaded env from %s", global_env)

        self.telegram_bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN") or ""
        if not self.telegram_bot_token:
            raise ValueError("TELEGRAM_BOT_TOKEN environment variable is required")
        if self.telegram_bot_token == "your_bot_token_here":
            # The literal from .env.example — a copied-but-unedited config.
            # PTB would otherwise fail much later with a cryptic InvalidToken.
            raise ValueError(
                "TELEGRAM_BOT_TOKEN is still the placeholder from .env.example — "
                "replace it with your real bot token from @BotFather"
            )

        allowed_users_str = os.getenv("ALLOWED_USERS", "")
        if not allowed_users_str:
            raise ValueError("ALLOWED_USERS environment variable is required")
        try:
            self.allowed_users: set[int] = {
                int(uid.strip()) for uid in allowed_users_str.split(",") if uid.strip()
            }
        except ValueError as e:
            raise ValueError(
                f"ALLOWED_USERS contains non-numeric value: {e}. "
                "Expected comma-separated Telegram user IDs."
            ) from e

        # Extra ids that act AS an allowed user — same bindings, same
        # sessions (a second personal account, or 1087968824 =
        # @GroupAnonymousBot so admins posting with «Remain anonymous»
        # keep their own topics). Format: "alias:canonical[,...]".
        aliases_str = os.getenv("KIKUBOT_USER_ALIASES", "")
        self.user_aliases: dict[int, int] = {}
        try:
            for pair in aliases_str.split(","):
                if not pair.strip():
                    continue
                alias_s, canon_s = pair.split(":", 1)
                self.user_aliases[int(alias_s.strip())] = int(canon_s.strip())
        except ValueError as e:
            raise ValueError(
                f"KIKUBOT_USER_ALIASES is malformed: {e}. "
                "Expected comma-separated alias:canonical Telegram id pairs."
            ) from e
        for alias, canon in self.user_aliases.items():
            if canon not in self.allowed_users:
                raise ValueError(
                    f"KIKUBOT_USER_ALIASES: canonical id {canon} is not in "
                    "ALLOWED_USERS — an alias must point at an allowed user."
                )
            if alias in self.allowed_users:
                raise ValueError(
                    f"KIKUBOT_USER_ALIASES: {alias} is listed in ALLOWED_USERS "
                    "too — an id can't be both a user and an alias."
                )

        # Tmux session name and window naming
        self.tmux_session_name = os.getenv("TMUX_SESSION_NAME", "kikubot")
        self.tmux_main_window_name = "__main__"

        # Claude command to run in new windows
        self.claude_command = os.getenv("CLAUDE_COMMAND", "claude")

        # Agent runtime: which CLI a new agent window runs. "claude" (Claude
        # Code, default) or "codex" (OpenAI Codex CLI). The runtime is an axis
        # orthogonal to transport (tmux/docker) — see runtimes.py. A binding's
        # runtime is a property of its window (WindowState.runtime), not of the
        # binding string. Consumed via runtimes.default_runtime() (validated,
        # availability-checked): the session picker's initial tab and the
        # runtime for never-bound auto-bind topics.
        self.default_runtime = (
            os.getenv("KIKUBOT_DEFAULT_RUNTIME", "claude").strip().lower()
        )
        # Codex CLI command (launched in a codex-runtime window). No `--name`
        # flag (unlike claude) — the tmux window name is set at creation.
        self.codex_command = os.getenv("CODEX_COMMAND", "codex")
        # Launch codex with --dangerously-bypass-approvals-and-sandbox. OFF by
        # default and it should STAY off on a normal host — OpenAI's docs do NOT
        # recommend it for personal machines (it's `danger-full-access`). If
        # codex's sandbox fails to init ("bwrap: setting up uid map: Permission
        # denied" on Ubuntu 24.04, where AppArmor's bwrap-userns-restrict profile
        # only covers /usr/bin/bwrap and codex falls back to its bundled bwrap),
        # the PROPER fix is `apt install bubblewrap` (+ load the AppArmor
        # extra-profile) — an admin/infra task that keeps codex sandboxed. This
        # flag is only a last resort for environments that are ALREADY externally
        # sandboxed (a locked-down container/VM).
        self.codex_bypass_sandbox = (
            os.getenv("CODEX_BYPASS_SANDBOX", "false").lower() == "true"
        )
        # Rich-message delivery (Bot API 10.2 sendRichMessage): where the
        # legacy path degrades (table → PNG image, long code → file attachment,
        # >4096 → [i/N] splitting), try ONE native rich message first — real
        # tables/headings/highlighted code, 32k char limit — falling back to
        # the proven MarkdownV2 pipeline on any failure. Kill-switch, default
        # on.
        # Buttons under a poll an agent writes as text (numbered questions,
        # lettered options — handlers/poll_buttons.py). Kill-switch, default on.
        self.poll_buttons_enabled = (
            os.getenv("KIKUBOT_POLL_BUTTONS", "true").lower() == "true"
        )
        self.rich_messages_enabled = (
            os.getenv("KIKUBOT_RICH_MESSAGES", "true").lower() == "true"
        )
        # Usage limits for the agent status card (inline `status`): Claude
        # Code reports them only to its statusLine command, so kikubot
        # launches ITS windows with `--settings` whose statusLine is
        # `kikubot statusline` — a tap that records them, then runs the
        # user's own status line unchanged. Opt-in: it changes the launch line.
        self.usage_limits_enabled = (
            os.getenv("KIKUBOT_USAGE_LIMITS", "false").lower() == "true"
        )
        self.agent_status_dir = self.config_dir / "agent_status"
        # Codex model of a voice call's relay thread (handlers/voice_relay.py);
        # empty = Codex's default. A small fast one keeps the hand-off short.
        self.voice_relay_model = os.getenv("KIKUBOT_VOICE_RELAY_MODEL", "").strip()
        # The language the user speaks on voice calls, by name ("English"):
        # the voice stays silent on speech in any other, as meant for someone
        # beside them (handlers/voice_call.py). Empty = it answers any.
        self.voice_call_language = os.getenv("KIKUBOT_VOICE_LANGUAGE", "").strip()
        # The machine's name in the inline `sessions` answer: a client that
        # talks to several bots counts live agents per machine by it.
        self.host_name = (
            os.getenv("KIKUBOT_HOST_NAME", "").strip()
            or socket.gethostname().split(".")[0]
        )
        # Root of Codex's rollout transcripts (~/.codex/sessions/YYYY/MM/DD/
        # rollout-*.jsonl). The monitor resolves a codex window's transcript by
        # matching a rollout's session_meta.cwd to the window's cwd (newest).
        # Override via CODEX_SESSIONS_PATH (e.g. non-default CODEX_HOME).
        codex_sessions = os.getenv("CODEX_SESSIONS_PATH")
        self.codex_sessions_path = (
            Path(codex_sessions).expanduser()
            if codex_sessions
            else Path.home() / ".codex" / "sessions"
        )
        # Bring every topic's agent back after tmux itself died (host reboot,
        # container rebuild): at boot, each topic whose window is gone is
        # relaunched resuming the session it ran. Off by default — a fresh
        # boot otherwise waits for the first message and offers the picker.
        self.auto_resume_agents = (
            os.getenv("KIKUBOT_AUTO_RESUME_AGENTS", "false").lower() == "true"
        )
        # GLM runtime (z.ai): Claude Code launched with `--settings <file>`,
        # whose `env` block points it at z.ai (ANTHROPIC_BASE_URL,
        # ANTHROPIC_AUTH_TOKEN, ANTHROPIC_DEFAULT_*_MODEL → glm-*). The file
        # overlays only that process; no file → no GLM picker tab. It holds
        # the API key: keep it 0600 and outside any repo.
        glm_settings = os.getenv("KIKUBOT_GLM_SETTINGS")
        self.glm_settings_path = (
            Path(glm_settings).expanduser()
            if glm_settings
            else self.config_dir / "glm-settings.json"
        )
        # Kimi runtime (Moonshot): same mechanism as GLM — a Claude Code
        # settings file whose `env` points `claude` at Moonshot's
        # Anthropic-compatible endpoint. No file → no Kimi picker tab.
        kimi_settings = os.getenv("KIKUBOT_KIMI_SETTINGS")
        self.kimi_settings_path = (
            Path(kimi_settings).expanduser()
            if kimi_settings
            else self.config_dir / "kimi-settings.json"
        )
        # Grok CLI command (launched in a grok-runtime window). Like codex,
        # no `--name` flag — the tmux window name is set at creation.
        self.grok_command = os.getenv("GROK_COMMAND", "grok")
        # Root of Grok's session store (~/.grok/sessions/<url-encoded-cwd>/
        # <session-id>/updates.jsonl). A grok window's transcript is resolved
        # by matching a group directory's decoded name to the window's cwd
        # (newest session inside wins). Override via GROK_SESSIONS_PATH
        # (e.g. non-default GROK_HOME).
        grok_sessions = os.getenv("GROK_SESSIONS_PATH")
        self.grok_sessions_path = (
            Path(grok_sessions).expanduser()
            if grok_sessions
            else Path.home() / ".grok" / "sessions"
        )

        # All state files live under config_dir
        self.state_file = self.config_dir / "state.json"
        self.session_map_file = self.config_dir / "session_map.json"
        self.monitor_state_file = self.config_dir / "monitor_state.json"

        # Claude Code session monitoring configuration
        # Support custom projects path for Claude variants (e.g., cc-mirror, zai)
        # Priority: KIKUBOT_CLAUDE_PROJECTS_PATH > CLAUDE_CONFIG_DIR/projects > default
        custom_projects_path = os.getenv("KIKUBOT_CLAUDE_PROJECTS_PATH")
        claude_config_dir = os.getenv("CLAUDE_CONFIG_DIR")

        if custom_projects_path:
            self.claude_projects_path = Path(custom_projects_path)
        elif claude_config_dir:
            self.claude_projects_path = Path(claude_config_dir) / "projects"
        else:
            self.claude_projects_path = Path.home() / ".claude" / "projects"

        self.monitor_poll_interval = float(os.getenv("MONITOR_POLL_INTERVAL", "2.0"))

        # Display user messages in history and real-time notifications
        # When True, user messages are shown with a 👤 prefix
        self.show_user_messages = (
            os.getenv("KIKUBOT_SHOW_USER_MESSAGES", "false").lower() == "true"
        )

        # Show thinking blocks in Telegram
        # When False, thinking content is hidden
        self.show_thinking = (
            os.getenv("KIKUBOT_SHOW_THINKING", "false").lower() == "true"
        )

        # (KIKUBOT_SHOW_TOOL_CALLS / KIKUBOT_SHOW_TOOL_RESULTS are gone: tool
        # plumbing is unconditionally suppressed from the chat — see
        # message-handling.md "What reaches the chat". /diff and /screenshot
        # are the sanctioned windows into it.)

        # Show hidden (dot) directories in directory browser
        self.show_hidden_dirs = (
            os.getenv("KIKUBOT_SHOW_HIDDEN_DIRS", "").lower() == "true"
        )

        # Boot default for table delivery (/tables): "rich" = Telegram draws
        # native tables (copyable, theme-aware), "image" = bordered-grid
        # screenshots (the legacy look). The runtime /tables toggle persists
        # in state.json and overrides this.
        _table_style = os.getenv("KIKUBOT_TABLE_STYLE", "rich").strip().lower()
        self.table_style_default = (
            _table_style if _table_style in ("rich", "image") else "rich"
        )

        # Root of the directory browser (new-session flow). Unset (default) →
        # legacy behavior: browsing starts at $HOME and "up" goes all the way
        # to /. Set it on shared or privacy-sensitive hosts to sandbox what
        # the bot ever offers (e.g. ~/projects): browsing starts there and
        # "up" stops there. Invalid value → warning + unset (fail open, the
        # browser must not go dark over a typo).
        self.browse_root: Path | None = None
        _browse_root = os.getenv("KIKUBOT_BROWSE_ROOT", "").strip()
        if _browse_root:
            candidate = Path(_browse_root).expanduser()
            try:
                candidate = candidate.resolve()
            except OSError:
                candidate = None  # type: ignore[assignment]
            if candidate is not None and candidate.is_dir():
                self.browse_root = candidate
            else:
                logger.warning(
                    "KIKUBOT_BROWSE_ROOT=%r is not an existing directory — ignored",
                    _browse_root,
                )

        # Deepgram API for voice message transcription (preferred)
        self.deepgram_api_key: str = os.getenv("DEEPGRAM_API_KEY", "")
        # Transcription language: empty = auto-detect (Deepgram detect_language,
        # covers ~35 langs incl. ru/en/id). Set a BCP-47 code (e.g. "ru") to pin
        # one language if auto-detect ever misbehaves. OpenAI fallback always
        # auto-detects regardless.
        self.deepgram_language: str = os.getenv("DEEPGRAM_LANGUAGE", "").strip()

        # OpenAI API for voice message transcription (fallback) and TTS
        self.openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
        self.openai_base_url: str = os.getenv(
            "OPENAI_BASE_URL", "https://api.openai.com/v1"
        )

        # TTS provider selection policy. "auto" = walk configured providers
        # by priority with fallback (Gemini → ElevenLabs → OpenAI). Any other
        # value locks to that single provider — no fallback, raises if it's
        # unavailable. Pinning avoids the "different voice on different
        # message" effect users see when Gemini times out and OpenAI silently
        # takes over. Values: "auto" | "gemini" | "elevenlabs" | "openai".
        self.tts_provider: str = os.getenv("TTS_PROVIDER", "auto").strip().lower()

        # Daily TTS spend ceiling in USD (upper-bound estimate, every provider
        # attempt counted — voice/safety.py). Reaching it turns voice off in
        # all topics until local midnight.
        self.tts_daily_budget_usd: float = _parse_tts_budget(
            os.getenv("TTS_DAILY_BUDGET_USD", "")
        )

        # Gemini TTS (preferred — expressive, audio tags, human-like)
        self.gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
        self.gemini_tts_model: str = os.getenv(
            "GEMINI_TTS_MODEL", "gemini-3.8-flash-tts"
        )
        self.gemini_tts_voice: str = os.getenv("GEMINI_TTS_VOICE", "Sulafat")
        # Temperature controls expressiveness (0.0=monotone, 2.0=wild).
        # ~1.0 gives natural conversational variation without overacting.
        self.gemini_tts_temperature: float = float(
            os.getenv("GEMINI_TTS_TEMPERATURE", "1.0")
        )
        # BCP-47 language code; explicit beats auto-detect per Google docs.
        # Empty default = Gemini auto-detects the language per request; set a
        # BCP-47 code (e.g. ru-RU) to pin it for single-language deployments.
        self.gemini_tts_language_code: str = os.getenv("GEMINI_TTS_LANGUAGE", "")
        # Style prefix prepended to every Gemini TTS prompt. Gemini parses
        # "Say/Speak X: ..." prefixes and applies the style to the whole
        # utterance — more reliable than inline pace tags (which burn off
        # after the first phrase). Empty string disables.
        self.gemini_tts_style_prefix: str = os.getenv(
            "GEMINI_TTS_STYLE_PREFIX",
            "Speak warmly like you're chatting with a close friend, "
            "at a brisk natural pace:",
        )

        # ElevenLabs TTS (secondary)
        self.elevenlabs_api_key: str = os.getenv("ELEVENLABS_API_KEY", "")
        self.elevenlabs_voice_id: str = os.getenv("ELEVENLABS_VOICE_ID", "")
        self.elevenlabs_model: str = os.getenv(
            "ELEVENLABS_MODEL", "eleven_multilingual_v2"
        )

        # OpenAI TTS (fallback)
        self.tts_voice: str = os.getenv("OPENAI_TTS_VOICE", "nova")
        self.tts_model: str = os.getenv("OPENAI_TTS_MODEL", "tts-1")

        # chat_id of a supergroup used for cross-cutting notices (voice
        # budget alerts today). Unset → those features are disabled; the
        # core bot doesn't need it. Optional plugins (mail, fleet's live
        # dashboards) also read it.
        notif_raw = os.getenv("NOTIFICATIONS_CHAT_ID", "").strip()
        self.notifications_chat_id: int | None
        if notif_raw:
            try:
                self.notifications_chat_id = int(notif_raw)
            except ValueError as e:
                raise ValueError(
                    f"NOTIFICATIONS_CHAT_ID must be an integer (got {notif_raw!r})"
                ) from e
        else:
            self.notifications_chat_id = None

        # Reaction-to-confirm: 👍 on an agent-originated topic message means
        # "yes, go ahead" — press Enter on an interactive prompt, or type «yes»
        # to an idle agent (busy agent → ignored). A short debounce lets an
        # accidental tap be taken back. Adds "message_reaction" to the polled
        # update types when enabled. See handlers/reaction_confirm.py.
        self.reaction_confirm_enabled: bool = (
            os.getenv("REACTION_CONFIRM_ENABLED", "true").lower() != "false"
        )
        self.reaction_confirm_emoji: str = (
            os.getenv("REACTION_CONFIRM_EMOJI", "").strip() or "👍"
        )
        try:
            self.reaction_confirm_debounce_sec: float = float(
                os.getenv("REACTION_CONFIRM_DEBOUNCE_SEC", "2.5")
            )
        except ValueError as e:
            raise ValueError(
                f"REACTION_CONFIRM_DEBOUNCE_SEC must be a number "
                f"(got {os.getenv('REACTION_CONFIRM_DEBOUNCE_SEC')!r})"
            ) from e

        # Reaction-ack default (/react persists the choice per-install; this is
        # only the value a fresh install starts with). ON by default — the bot
        # puts 👀 on your message the instant the agent takes it into context (a
        # read-receipt). Note: Telegram pushes a reaction notification per
        # message; set false (or mute reactions client-side) if that's noise.
        self.reaction_ack_default: bool = (
            os.getenv("KIKUBOT_REACTION_ACK", "true").lower() != "false"
        )

        # Task-pin mode: auto-pin a user message that reads as a NEW TASK —
        # at least pin_tasks_min_chars characters AND sent to an idle agent
        # (a short "yes, do it" or a mid-turn follow-up never pins). ON by
        # default in every topic; /pin toggles it per topic. The threshold is
        # the only other knob; the idle check is hard-wired because without
        # it every long clarification mid-conversation would pin too.
        self.pin_tasks_default: bool = (
            os.getenv("KIKUBOT_PIN_DEFAULT", "true").lower() != "false"
        )
        try:
            self.pin_tasks_min_chars: int = int(
                os.getenv("KIKUBOT_PIN_MIN_CHARS", "150")
            )
        except ValueError as e:
            raise ValueError(
                f"KIKUBOT_PIN_MIN_CHARS must be an integer "
                f"(got {os.getenv('KIKUBOT_PIN_MIN_CHARS')!r})"
            ) from e

        # --- Server-layout knobs (portability) -------------------------------
        # These default to this server's layout but every one is overridable
        # so the bot runs unchanged on a plain host.

        # Path to the external `preview` CLI binary and its registry file
        # (written by that CLI). Core keeps these two ONLY for the worktree
        # teardown's best-effort `preview down` (handlers/worktrees.py) —
        # everything display-related about previews lives in the fleet
        # plugin. Missing binary/registry → teardown just skips the step.
        self.preview_bin: Path = Path(
            os.getenv(
                "KIKUBOT_PREVIEW_BIN", str(Path.home() / ".local" / "bin" / "preview")
            )
        ).expanduser()
        self.preview_registry_path: Path = Path(
            os.getenv(
                "KIKUBOT_PREVIEW_REGISTRY",
                str(Path.home() / ".local" / "state" / "preview" / "registry.json"),
            )
        ).expanduser()
        # Roots (relative to $HOME) for name-based topic auto-bind: a topic
        # named "foo" binds to ~/<root>/foo, first root wins. Default matches
        # this server's ~/projects + ~/agents layout.
        _roots_raw = os.getenv("KIKUBOT_TOPIC_DIR_ROOTS", "projects,agents")
        self.topic_dir_roots: tuple[str, ...] = tuple(
            r.strip() for r in _roots_raw.split(",") if r.strip()
        ) or ("projects", "agents")

        # Docker-agent integration (optional). When DOCKER_AGENTS_ENABLED=true,
        # topic bindings of the form "docker:<name>" route to containers
        # instead of tmux windows. Default off — existing tmux-only deploys
        # are unaffected until this flag flips.
        self.docker_agents_enabled = (
            os.getenv("DOCKER_AGENTS_ENABLED", "").lower() == "true"
        )
        self.docker_agents: list[DockerAgentConfig] = self._load_docker_agents()

        # /inject endpoint (fire-and-forget task injection). Feature-
        # flagged on KIKUBOT_INJECT_TOKEN — empty → server doesn't start.
        self.inject: InjectConfig = _parse_inject_config(os.environ, Path.home())

        # Scrub sensitive vars from os.environ so child processes never inherit
        # them. Values are already captured in Config attributes above. A
        # deployment can name EXTRA sensitive vars (e.g. plugin webhook tokens)
        # via KIKUBOT_SENSITIVE_EXTRA — they're stripped here, BEFORE the tmux
        # server starts, so the core stays plugin-agnostic (a plugin's own late
        # scrub at import is only a fallback). `tmux_manager._scrub_session_env`
        # consults this same resolved set.
        self.sensitive_env_vars: set[str] = SENSITIVE_ENV_VARS | {
            v.strip()
            for v in os.getenv("KIKUBOT_SENSITIVE_EXTRA", "").split(",")
            if v.strip()
        }
        for var in self.sensitive_env_vars:
            os.environ.pop(var, None)

        logger.debug(
            "Config initialized: dir=%s, token=%s..., allowed_users=%d, "
            "tmux_session=%s, claude_projects_path=%s",
            self.config_dir,
            self.telegram_bot_token[:8],
            len(self.allowed_users),
            self.tmux_session_name,
            self.claude_projects_path,
        )

    def is_user_allowed(self, user_id: int) -> bool:
        """Check if a user (or an alias of one) is in the allowed list."""
        return self.canonical_user_id(user_id) in self.allowed_users

    def canonical_user_id(self, user_id: int) -> int:
        """Resolve an aliased id to its canonical allowed user (identity otherwise)."""
        return self.user_aliases.get(user_id, user_id)

    def _load_docker_agents(self) -> list[DockerAgentConfig]:
        """Read docker-agent configs from process environment.

        Thin wrapper around :func:`_parse_docker_agents` — keeps the
        env-reading side effect out of the pure parser so tests can
        feed a mapping directly.
        """
        return _parse_docker_agents(os.environ, Path.home())

    def get_docker_agent(self, name: str) -> DockerAgentConfig | None:
        """Look up a docker agent by its short name (case-insensitive).

        Topic names are often capitalized ("Assistant") while agent slugs are
        lowercase — match leniently and return the canonical agent.
        """
        lname = name.lower()
        for agent in self.docker_agents:
            if agent.name.lower() == lname:
                return agent
        return None

    def active_docker_agents(self) -> list[DockerAgentConfig]:
        """Docker agents that should be read/driven right now.

        Returns ``[]`` when the feature flag is off even if
        ``DOCKER_AGENTS`` lists entries — this is the single gate that
        session_monitor, session_manager and friends consult so the
        flag reliably disables every docker code path at once.
        """
        if not self.docker_agents_enabled:
            return []
        return list(self.docker_agents)


def _preload_dotenv() -> None:
    """Load `.env` files into `os.environ` at module import.

    Duplicates the load done inside `Config.__init__` (cheap, idempotent with
    `load_dotenv`'s default `override=False`) so plugin `.config` submodules,
    which we import BEFORE `Config()` runs (see below), can see their tokens
    in `os.environ`. Kept inside `Config.__init__` too so tests that construct
    a `Config()` directly (in a fresh process without our module-level pass)
    still get `.env` loading.
    """
    local_env = Path(".env")
    global_env = kikubot_dir() / ".env"
    if local_env.is_file():
        load_dotenv(local_env)
    if global_env.is_file():
        load_dotenv(global_env)


# Captured BEFORE the .env preload below: True when KIKUBOT_DIR was a real
# exported environment variable (shell profile / systemd unit), False when it
# is absent or arrives only via `.env`. A `.env`-only KIKUBOT_DIR is visible to
# the bot but NOT to processes started outside it — the bot exports it into
# its own tmux session (tmux_manager._export_kikubot_dir), but a `claude` run
# from a plain shell would still write session_map.json to ~/.kikubot.
# main.py uses this to warn at startup.
kikubot_dir_from_shell: bool = "KIKUBOT_DIR" in os.environ

# Ordering matters:
#   1. Load `.env` into `os.environ`.
#   2. Give plugins a chance to capture their own tokens: each plugin's
#      `.config` submodule reads its tokens at import time and pops them
#      (plugin-owned scrub). Doing this BEFORE `Config()` guarantees the
#      plugin captures its token even when the deployment lists that token
#      in `KIKUBOT_SENSITIVE_EXTRA`.
#   3. `Config()` then reads the rest and scrubs its own list.
# After steps 2 + 3, `os.environ` is clean and any subsequently-spawned tmux
# server inherits no secrets. `plugins` doesn't import `config`, so no
# circular import risk.
_preload_dotenv()
_plugins.preload_configs()

config = Config()
