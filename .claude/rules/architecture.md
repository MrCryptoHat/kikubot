---
paths:
  - "src/kikubot/**"
  - "tests/**"
---

# System Architecture

The module inventory is the docstrings: every `src/kikubot/**/*.py` opens with a
one-line summary, so `ls` + first lines *is* the map. This file carries only what
reading the code won't tell you — decisions that look arbitrary until you know
why, and invariants that span two files and break silently.

Topic ↔ binding ↔ session: topic-architecture.md. Queue, rate limits, rendering:
message-handling.md. Per-runtime behaviour: runtimes.md. Worktree agents:
worktree-agents.md.

## Cross-file invariants — these break silently

- **`_action_home_tab` (`handlers/commands.py`) ↔ `_SES_TAB_PREFIXES` (`handlers/callbacks.py`)** — the agent panel returns to a button's *home tab* after the action and after a cancel. Moving a button between tabs means editing BOTH; miss one and the panel repaints on the wrong tab with no error. Cancel carries the tab in its payload (`cm:can:<tab>:<wid>`).
- **`codex_transcript_parser` / `grok_transcript_parser` must emit the SAME `ParsedEntry` as `transcript_parser`** — everything downstream (queue, rendering, voice, diff) is runtime-agnostic because of that. A parser that invents a field forks the pipeline.
- **`docker_driver` mirrors `tmux_manager`'s chunking and pacing** (200-char chunks, 0.5–1.5 s post-text delay, 1 s gap after `!`). The numbers are tuned against the TUI's input handling, not arbitrary — changing one transport without the other makes docker agents drop characters. The in-container tmux session name is hard-coded `claude`.
- **`session_monitor` holds no per-runtime branch** — it iterates `runtimes.monitored_runtimes()` and calls the interface. A new CLI is one `AgentRuntime` subclass, never an `if` here.
- **A file a container can write is opened with `opener=utils.regular_opener`** (session map, transcripts, `asks/` records; `regular_nofollow_opener` where a symlink has no business) — a FIFO planted there blocks a plain `open` for good: on the event loop every topic froze, in an executor thread one more hangs per poll. Cap what you read from it too.
- **Busy/queue checks go through `session_manager.is_agent_working` / `agent_has_queued_input`**, never `terminal_parser.is_claude_working` directly — the wrappers dispatch on `WindowState.runtime`, and codex/grok have no `─` chrome to anchor on.

## Agent panel — decisions that look arbitrary

Layout and colour came from live use and a design review; the code shows *what*, not *why*.

- Active tab is marked `▸ Label` — the icon is *replaced* by the pointer. A suffix marker was tried first and overflowed the 3-buttons-per-row width, so Telegram clipped it.
- The nav row keeps `⏎` next to `↓` — a design review proposed isolating them and it was reverted; the single row is the user-confirmed layout.
- «Actions» is deliberately **two** rows so the pane photo stays on screen. 🌳 and ➕ get a full-width row each: paired, Telegram clipped «➕ One more agent» on a phone.
- Colour grammar (`KeyboardButtonStyle`): red in the always-visible grid = only 🗑 delete-agent. Clear and End are **neutral in the grid by user preference** — their red confirm step is where the loss warning lives. Blue = the primary tap. Green = restart/new confirms only, and green **never** sits in the grid (red-adjacent green reads as blotchy). `_DESTRUCTIVE_CONFIRMS` / `_FORWARD_CONFIRMS` pick the confirm colour.
- Restart and New are not destructive, but ride the same confirm keyboard: the confirm-button label is the ONLY place the «same dialog» vs «from scratch» difference is spelled out.
- Buttons are runtime-capability-gated (`session_manager.agent_supports` → `AgentRuntime.panel_actions`), slashes resolve via `AgentRuntime.panel_slash`. Survivors repack into rows so no gaps appear. No `if codex:` in the builder — a third agent is a capability set plus optional slash/renderer entries.
- 🌳 appears only when `session_manager.can_offer_worktree(wid)` — a plain non-repo folder hides it rather than erroring on tap.
- Tab switch = `editMessageReplyMarkup` only (no upload); refresh and post-action repaints = `editMessageMedia`.

## Interactive prompts — why text is surfaced at all

Normally the user just reads the screenshot. Two widgets are exceptions, and both exist because **Claude Code holds the whole turn out of JSONL until the user answers** — pre-answer, the pane (or the plan file) is the only source.

- **AskUserQuestion** → prose above the widget + the question text, posted once per appearance (`_auq_text_sent`). Options stay on the photo; the question is surfaced because it often runs past the crop. After the answer the turn lands in JSONL and two de-dups fire from `bot.handle_new_message`: `consume_pending_prose_upgrade` (re-delivers clean prose, running the same `render_tables_for_chat` as the normal path, so a table in that prose still becomes its own photo) and `consume_pending_ask_tool_use` (suppresses the would-be `**AskUserQuestion**(…)` message).
- **ExitPlanMode** → surfaced from the plan **FILE**, not the pane. `plan_parser` takes **only the basename** from the widget and resolves it against `session_manager.plans_dir_for_binding`: agent-controlled pane text must never supply a usable path. Post-answer the JSONL plan entry is skipped via `consume_pending_plan_text`.
- The ExitPlanMode UI pattern anchors on `ctrl[-+]g to edit`. **A stale anchor degrades silently** — the widget falls through to the generic permission-prompt match, the photo still works, and only plan surfacing quietly stops.
- Pane-lifted text is home-relativized (`/home/<user>/…` → `~/…`) and dash-only decoration rows are dropped. Agent-authored JSONL content is **never** rewritten.
- Everything here fails open: parse miss, unreadable plan file, nothing parseable → photo only.

## Media — codex's composer

Inbound images for a `native_image_input` runtime go through `session_manager.send_composer_image`, and the sequence matters: type path → poll for `composer_image_token` → caption → **one** Enter, all under a single `send_lock`. **In codex Enter SUBMITS** — pressing it to "attach" sends the image alone and splits the caption into a second turn. Claude's runtimes instead get the `(image attached: <path>)` text marker and read the file themselves. After a successful attach the bot echoes the image back to the chat (`media.image_echo`) — parity with Claude, whose Read tool_result surfaces it.

## Status polling — what the 1 s loop owns

Interactive-UI detection, dead-window cleanup (30 s grace; liveness = the pane's shell no longer holds its terminal, `tmux_manager.pane_agent_running` — never a process-name match, which broke on codex, on version-named native installs and on every CLI self-update), the orphan-window janitor (90 s grace — reaps tmux windows no binding points at, which is what stops `kikubot-2`, `kikubot-3`… piling up on one directory), the typing heartbeat, the CLI self-update canary, and the backstop topic-existence probe. Why `reopen_forum_topic` is the only probe that works: topic-architecture.md. It publishes **no** chat status line — see message-handling.md «What reaches the chat».

**An unbind is half a kill** — the janitor reaps the now-unbound window 90 s later. So the stale-binding check unbinds only after `STALE_BINDING_GRACE` of the window missing from every listing, never on `TmuxReadError` (tmux unreadable ≠ no windows), and via `unbind_lost_window`, so a window that turns up alive goes back to its topic instead of dying. Before any orphan kill the janitor also asks `topic_remembering_window` — a binding can vanish without that record (a restart between unbind and kill did it once) — and binds only after its notice reached the topic, so a deleted topic never gets a window. That chain killed 21 working agents (2026-10/11): tmux silently cuts a `-F` row that takes over 100 ms to expand (`FORMAT_TIME_LIMIT`), and libtmux read its cut 136-field rows as "no session". Hence `tmux_manager` runs the tmux CLI itself with short formats accepted only whole, and targets windows by `@id`, the session by `$id`, never by name (`-t kikubot` also matches `kikubot-x`).

`task_pin`'s idle check runs on the **pre-send** pane: after the send the agent is busy with this very message. Pinning needs *Pin messages* + *Delete messages* admin rights and fails soft to a WARNING without them.

## Extension points

- **Post-slash renderers** (`callbacks._POST_SLASH_HANDLERS`) — for TUI-only slash commands that leave no JSONL trace (`/context`, `/status`). The hook captures the pane, parses it, posts a message before the default photo refresh; a parse miss silently falls back to the photo. Another data renderer = one parser module + one dict entry.
- **Agent status** (`agent_status.py`, inline `status`) — built only from caches (the 1 s poll's pane note, the monitor's `latest_usage`, the `kikubot statusline` snapshot), never by capturing or typing into a pane on the query path: a client polls it every few seconds while its sheet is open. Inline `screen` (`pane_screen.py`) is the deliberate exception: the capture IS its answer, read-only, one tmux call of a few ms. Inline `keys` is the only inline query that TYPES: its guards live in `terminal_keys.py` + `SessionManager.send_key_tokens` (allow-list, `.` terminator, Enter/C-c/C-d/Clear last only, the agent-running check under the send lock and again before the last key, the `FINAL_SETTLE_SEC` wait after any Enter/Ctrl-C into that pane, and the runtime's `would_exit_on_*` screen reads). The running check is the rule; the exit reads are best-effort. All of it keeps keys out of the bare shell an exited agent leaves — don't loosen any of it. A «label: value» fact is one `ITEM_PROVIDERS` entry; the JSON is a contract other apps code against (docs/agent-status-format.md) — a breaking change bumps `v`.
- **The agent's question as data** (`ask_state.py`, `handlers/ask_answer.py`) — a PreToolUse/PostToolUse hook on AskUserQuestion keeps `asks/<session>.json` (host: `kikubot hook`, carried by the `--settings` file every bot-launched Claude window gets, `agent_status.write_agent_settings`; containers: their own hook). Esc fires no hook, so a record counts only while `current_ask` sees that widget on the pane. Answering (`/answer`, the photo's option buttons, a message as own text) is a typing path like inline `keys`: it runs under `SessionManager.drive_keys` (send lock for the whole walk, the keys guards on every press) and reads the screen before and after each key — a step that didn't land stops the walk. Don't press ahead without that check: a stray digit or Enter answers the question wrongly, for good.
- **Voice calls** (`codex_voice.py`, `handlers/voice_call.py`, docs/voice-format.md) — a `voice-offer.sdp` document in a topic is a call request, never the agent's file; the answer goes out by inline `voice`, never as a post (that would notify the phone and the watch on every call and linger if the caller died). Gated on the runtime's `voice_calls`; one start at a time, because realtime notifications name only the thread. The call itself has the session's whole power and runs without the bot.
- **Plugins** (`plugins.py`) — the rclone mount stack (`drive`) and preview fleet + live dashboards (`fleet`) live in kikubot-plugins. Core keeps only the seams they consume: `notifications_chat_id`, `preview_bin`/`preview_registry_path`, `session.live_dashboard_message_ids`, per-agent `vnc_url`, and the hooks `status_sections`/`status_buttons`/`callback_dispatch`/`on_agent_retired` (a docker sub-agent torn down with its topic — fired from `teardown_sibling`, never for a stop it can come back from). Contract in the module docstring.

## State files

- `~/.kikubot/asks/<session_id>.json` — the pending AskUserQuestion of a host session (hook-written, pruned after 7 days); a container's sit in `asks/` beside its session map.
- `~/.kikubot/state.json` — thread bindings, window states, display names, read offsets, `voice_mode_topics`, `diff_mode_topics`, `live_dashboard_message_ids`, `topic_sessions`, `topic_roles`. The SessionStart hook reads it too (`hook._topic_role`), so a rename there is a hook change.
- `~/.kikubot/session_map.json` — host-side hook output, keyed `<tmux_session>:<window_id>`.
- `~/.kikubot/monitor_state.json` — poll byte offset per JSONL file.
- Per docker agent (paths from `DOCKER_AGENT_<NAME>_*`): `workspace_host_path` (= `/workspace` in-container), `claude_home/projects` (extra JSONL root the monitor scans), `ipc_dir/{browser-live.json,current.png}` (daemon-owned), `session_map_path` (per-agent hook output keyed `docker:<agent>`, merged with the host map on read).

## Key Design Decisions

- **Topic-centric, binding value is the universal route key** — `thread_bindings[user][thread]` holds `@<id>` or `docker:<agent>`; everything that used to key on "window_id" keys on this. No centralized session list — topics *are* the list.
- **Feature flag `DOCKER_AGENTS_ENABLED`** — off ⇒ `config.active_docker_agents() == []` and every docker path is a no-op; tmux-only deployments see zero change.
- **Hook-based tracking, two sources** — host hook → `session_map.json` keyed `<tmux>:<wid>` (prefix stripped on read); each docker agent's in-container hook → its own map keyed `docker:<agent>` (key *is* the binding value); merged on read.
- **Startup re-resolution** — tmux window IDs reset on tmux-server restart; `resolve_stale_ids()` re-maps by persisted display name; old name-keyed `state.json` is auto-migrated; docker bindings are kept verbatim (no tmux window to re-resolve — otherwise a restart would silently drop the topic↔container link). (Topic lifecycle / orphan-window reaping — see topic-architecture.md.)
- **Restart is the one transport-specific handler** — `_restart_agent(window_id, *, fresh)` keeps a local branch (tmux: `/exit` + relaunch `claude` ±`--resume`; docker: `kill_session` + `start_session(resume_session_id=…)`) and is shared by `_handle_cmd_restart` (fresh=False, resumes current session) and `_handle_cmd_fresh` (fresh=True, brand-new session_id; old session JSONL untouched → still in `/resume` picker). The restart dance is genuinely different per transport. **When there is no window left to restart** (agent crashed, dead-window reaper took it with the binding), both 🔄 and `/restart` fall through to `handlers/agent_restart.revive_topic_agent`, which rebuilds it from the topic's memory — folder, runtime, and as a `--resume` the dead window_state's own id while it survives, then the newest of the topic's own conversations (`topic_sessions`, a per-topic history); the folder's newest session no other topic has run only for a topic older than that history (in a folder several topics share, the newest is another topic's — the picker likewise stars the topic's own and puts other topics' last, never hides them: a closed topic keeps its claims). That is the ONLY path that creates a window without a picker tap, and it is deliberate: the user asked for this exact agent back. **Docker bindings have no window to rebuild** — their agent is a tmux session inside the container, which a `docker restart` wipes for every sibling — so they get their own revive (`agent_restart.revive_docker_agent` + the offer keyboard around it, see sibling-agents.md), reached from the panel, a failed send, or the status poll's notice. Everything else routes through `SessionManager` wrappers. (`claude --resume` semantics / `window_state` override — see topic-architecture.md.)
- **A topic's role (`/role`) rides the SessionStart hook, not `--append-system-prompt`.** Claude Code records a conversation's system prompt on its first request and resends it verbatim on every resume until compaction (`--system-prompt-snapshot`, on by default), so a role passed at launch never reaches a conversation that already exists; the hook's `additionalContext` lands on startup, resume, `/clear` and compact alike. The hook finds the topic by its binding in state.json, else by `KIKUBOT_TOPIC` (`create_window(env=SessionManager.topic_env(…))`): SessionStart fires before the bot binds a fresh window. Hookless runtimes (Codex, Grok) hear a role once, as a message. A container's hook can't read state.json, so `_sync_docker_roles` (on every save, writes only on change) keeps its topics' roles in `topic-roles.json` beside its session map — only that container's bindings, never read back: the container can write there.
- **Quiet turns + `(no reply)` — a turn the chat's user didn't start shows them only its outcome.** A prompt opening with `quiet_turn.QUIET_TURN_MARKER` (e.g. a plugin's mail wake) makes `handle_new_message` hold every event of that binding — no steps, no typing indicator, not the prompt — until the pane is idle and the transcript still for `SETTLE_SEC`; then only the turn's last text goes through normal delivery. The JSONL has no reliable per-entry end-of-turn mark, hence the inference (and `MAX_QUIET_SEC` as a backstop). The user writing to that agent releases the turn at once (`delivery.deliver_user_text`). A text that is exactly `bot.NO_REPLY_MARKER` is never relayed. Neither marker is in `hook._AGENT_BRIEF`: an agent that knows it may stay silent can start swallowing replies its user waits for.
- **MarkdownV2 with fallback / no parse-layer truncation** — see CLAUDE.md; `transcript_parser` preserves full content, `split_message` is the only split point.
