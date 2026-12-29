# Changelog

Notable changes to Kiku Bot (ccbot until 2026-11). Format loosely follows
[Keep a Changelog](https://keepachangelog.com/); versions follow
[SemVer](https://semver.org/) (0.x: minor = features, patch = fixes).

## [Unreleased]

### Added

- **The model picker offers every model Claude Code does.** The status sheet
  had four families written into the bot; it now shows the CLI's own `/model`
  menu, asked at start and every 6 h, with older versions under «More models»
  (a result of its own, `status.v1.models.json`, for clients that read it) —
  [docs/agent-status-format.md](docs/agent-status-format.md).
- **A project's permanent links in one list.** An agent that hands over a
  dashboard or a published page writes `(save link: <url> | <title> | <note>)`;
  the chat shows a link, and a client reads the project's whole list with the
  inline query `links` (and deletes from it) —
  [docs/agent-status-format.md](docs/agent-status-format.md#links). Worktrees,
  ➕ siblings and container agents share their project's list. It lives only in
  `~/.kikubot/project_links.json`: back it up.
- **The bot knows an agent's turn runs without reading the screen.** Claude
  windows it starts fire async hooks (turn start, tool, end, interrupt, a
  failed request, compaction) and Codex's rollout marks each turn; a busy
  form the screen parser doesn't know yet no longer reads as idle. Windows
  already running get it at their next launch.
- **What an agent is doing, in the status.** `activity` (thinking, writing,
  tool, subagents, compacting, retrying), `last_error` with its kind (sign-in,
  billing, safeguards, limit, temporary) and a «Now» section: the running tool
  and its time, the retry attempt, background commands —
  [docs/agent-status-format.md](docs/agent-status-format.md). `sessions` lists
  the idle topics that stopped on an error (`errors`).
- **Unknown screens get reported.** A status line the parser doesn't know, or
  a screen that doesn't look busy while the turn runs, is kept in
  `unknown_screens.json` and told once to the notifications chat.
- `scripts/probe-states.py [codex]` checks an agent CLI against the parser
  after an update: a throwaway agent through command, thinking, a silent
  server, 529s, compaction and Esc.
- **Agent status in one tap.** With inline mode on (@BotFather `/setinline`),
  `@yourbot` in any chat lists your agents as cards: working or idle, model,
  context fill, mode, branch, session stats, and with
  `KIKUBOT_USAGE_LIMITS=true` Claude Code's usage limits with their reset
  times. `status <chat_id>:<thread_id>` also returns JSON for apps that draw
  their own screen — [docs/agent-status-format.md](docs/agent-status-format.md).
  A docker agent signed in to the host's account shows them too, once
  `DOCKER_AGENT_<NAME>_HOST_ACCOUNT=true` says so.
- **Talk to an agent by voice** from a client app. The phone sends a
  WebRTC offer in pieces through inline queries, never through the
  topic. A Codex topic takes the call into its live session. A Claude Code
  topic takes it through a hidden Codex relay: each request reaches the agent
  as a message, shows in the topic (🎙), and its answer goes back to the
  voice. The bot tells the voice whose agent it speaks for and returns the
  call's answer the same way. A topic's status JSON says `voice: true` where
  a call goes through. The client can send the user's speech style with the
  offer, and an agent's folder can hold its own voice instructions
  (`.kikubot/voice.md`); each call's first request tells the agent about
  both. Audio then goes between the phone and OpenAI on
  the ChatGPT plan Codex is signed in with —
  [docs/voice-format.md](docs/voice-format.md).
- **`KIKUBOT_VOICE_LANGUAGE`**: the language you speak on voice calls. The
  voice stays silent on any other, taking it as talk to someone beside you,
  and hands none of it to the agent.
- **Which agents run, per group, in one query:** the inline query
  `sessions <chat_id>` gives the state of every topic in that group with an
  agent, and the machine's name (`KIKUBOT_HOST_NAME`) for apps that count
  agents per machine ([format](docs/agent-status-format.md#sessions)).
- **The agent's terminal as text** for apps that draw it themselves: the
  inline query `screen <chat_id>:<thread_id>` returns what the /agent photo
  shows (colours, cursor, size), and `back=<N>` adds history above it.
  Format in [docs/agent-status-format.md](docs/agent-status-format.md#screen).
  The inline query `keys` presses keys there (or `Clear`s the input box) and
  answers with the screen after them, in one round trip; keys go only to a
  pane whose agent holds its terminal
  ([format](docs/agent-status-format.md#keys)). A resent query reports what
  its keys did instead of typing them again, keys that arrive more than 8 s
  late are refused, and an unchanged screen is answered with its meta alone.
- **Session actions** in the status JSON (`commands`): new agent, worktree,
  compact, clear, rewind, resume, background, edit screenshots, restart, end,
  each a command the topic accepts, grouped and marked for confirmation, for
  a client's menu ([format](docs/agent-status-format.md#session-actions)).
  New commands behind them: `/sibling` and `/worktree` (the panel's ➕ and
  🌳), `/bgtask` (Ctrl+B on the running tool, only while one runs) and
  `/delete` (the panel's 🗑: only for a worktree agent or a sibling, with the
  same confirm, never for a topic's own agent).
- 🌳 (an agent on its own branch) is offered in any agent's git-project
  topic, Codex and Grok included: the bot makes the worktree itself and the
  new topic picks its own agent.
- **`/mode`** shows the agent's permission mode; `/mode plan` (or `manual`,
  `accept_edits`, `auto`) switches it.
- **`/role` — a topic's standing instructions.** `/role <text>` gives the
  topic a role that outlives every session in it: each Claude session the
  topic starts, resumes, clears or compacts gets it from the SessionStart
  hook, and a running agent is told at once. `/role` shows it, `/role off`
  removes it. A container agent gets it once its own SessionStart hook reads
  the file the bot keeps beside its session map
  ([docker-agents.md](docs/docker-agents.md)). Apps get it as the session action `role` (it takes text: `input`) and its
  current text from the inline query `role <chat_id>:<thread_id>`
  ([format](docs/agent-status-format.md#role)).
- **The agent's questions as buttons.** When a Claude agent asks a question
  with options (AskUserQuestion), its photo in the topic gets one button per
  option: tap to answer, tick several and «Next», «Submit answers» on the
  review; a plain message is your own answer to the question on screen (now
  for multi-choice questions too). The bot gets the question as data from a
  hook in the settings it launches its agents with, so this needs the agent
  started (or restarted) by this version; a container needs its own hook
  ([docker-agents.md](docs/docker-agents.md)). Apps see `ask` in the status,
  fetch the question with the inline query `ask <chat_id>:<thread_id>` and
  answer every question at once with `/answer <id> 1:2 2:1,3`
  ([format](docs/agent-status-format.md#ask)). Each key is checked against
  the agent's screen before and after it is pressed; an answer for another
  question presses nothing.
- **Buttons for a poll the agent writes.** A reply that asks in the shape
  «1. Question?» / «- A. option» (several questions, «(several)» for
  multi-choice, Say «word» for a go-ahead) gets short buttons under it, a row
  per question («⭐1A» «1B»): one tap for a lone question, «As advised» for
  the agent's advice whole, or tick and «Send», which replies «1A, 2BC». The
  text stays as written; apps get the parsed poll from the inline `ask`
  query as kind `text`. Off with `KIKUBOT_POLL_BUTTONS=false`.
- **End a voice call by saying so.** The voice now knows that «отбой»,
  «положи трубку», «заверши звонок» and a few more phrases at the end of what
  the user says mean a short goodbye, with nothing passed to the agent. A
  client app hangs up on those phrases itself
  ([docs/voice-format.md](docs/voice-format.md) §3).

### Changed

- **«typing…» stays on for the whole turn.** It used to lapse after a minute
  with nothing new in the transcript: a long command, long thinking, an API
  retry. It now follows the turn (the screen or the agent's turn events), and
  comes back two seconds after each reply instead of up to four. status.v1
  says so: `"typing": "turn"`.
- **Topic titles of extra agents lead with their project.** A ➕ or 🌳
  topic is titled «Project ✚ name» or «Project 🌳 task»
  (`topic_titles.INLINE`; off brings back the old shape). The left part is the project topic's own
  title, so a client app can group topics by it; «➕ my-app-2-notes» couldn't
  be split. Both shapes are read, and renaming a topic of either shape names
  its agent as before. `kikubot retitle-topics` lists the old titles it
  would rename; `--apply` renames them. It leaves any title the owner gave
  by hand. The bot now records each topic's title as it sees it.

- A voice call's relay spends about a third less of the ChatGPT plan per
  request: its thread gets a short prompt of its own instead of Codex's
  coding prompt, and no permission, environment or apps blocks (measured on
  gpt-6-luna: ~25k tokens per request down to ~16k).
- **Renamed: ccbot is now Kiku Bot** — package and command `kikubot`, data dir
  `~/.kikubot`, variables `KIKUBOT_*`, tmux session `kikubot`, plugins
  `kikubot.<name>`, repository `MrCryptoHat/kikubot`. The old names are not
  read any more: an existing install upgrades through commit `aeed5005d18f`,
  which moves it over by itself on its first start while agents keep running.
  See [docs/upgrading-from-ccbot.md](docs/upgrading-from-ccbot.md).
- **No bottom menu any more.** The 🖥️ Server / 👾 Agent keyboard opened by
  itself, after every sent message or on entering the topic, so it is gone:
  each topic that may hold it gets it removed with the bot's next message
  there. Type `/` instead: `/agent` (the control panel, was `/commands`) and
  `/server` (the summary, was `/status`) lead the command list. `/commands`,
  `/status` and `/menu` still work, unlisted.

### Removed

- **Task pinning.** The bot no longer pins big task messages. `/pin`,
  `KIKUBOT_PIN_DEFAULT` and `KIKUBOT_PIN_MIN_CHARS` are gone, and the bot no
  longer needs the *Pin messages* right. What is already pinned stays.

### Fixed

- **The bot starts without a network and connects when there is one.** With
  Telegram out of reach at that second it gave up after one try and stayed
  down, after a reboot too.
- **A ➕ agent starts in the project's folder**, not in the subfolder its
  parent's agent happened to be working in.
- **A voice call no longer fails on a long conversation in a non-Latin
  script.** The conversation's tail is read from a fixed distance to its end;
  when that point fell inside a letter, every call to the topic got `failed`
  («Codex refused») until the agent wrote something more.
- A working agent no longer reads as idle while Claude Code shows its «1: Bad
  2: Fine 3: Good 0: Dismiss» rating row above the input box.
- **The bot answers in topics Telegram won't let it address.** In some new
  topics every message of the bot failed with «Message thread not found», though
  the topic was alive; it now writes there as a reply to the topic's first
  message. Such a topic is no longer taken for a deleted one, which would have
  ended its agent.
- **macOS: agents no longer run at a lowered CPU priority.** The launchd plist
  had no `ProcessType`, so the tmux server and everything under it, builds
  included, ran several times slower. An installed copy needs replacing, and
  the tmux server starting anew: SETUP.md, step 8.
- **A voice call says when Codex isn't running.** With no Codex daemon on the
  machine the phone got `failed` («Codex refused»); it now gets `no_codex` —
  [docs/voice-format.md](docs/voice-format.md).
- The model picker offers a newer version of the model an agent runs: a
  session on Opus 5.5 lists Opus 5.6 too, once any agent here has run it.
- Restarting an agent whose folder is on a remounted disk works at once: its
  window sat in the disconnected mount, the CLI failed to start there, and the
  agent came back only when the dead-window check rebuilt it.
- **Restart works again with background work running** on Claude Code 2.1.354:
  its redrawn «Background work is running» screen wasn't recognized, so the
  restart gave up instead of offering «stop and restart».
- A busy agent no longer reads as idle (status, «typing…», the restart and
  /inject busy checks) while Claude Code retries the API («529 Overloaded ·
  retrying in 5s · attempt 5/10», «Waiting for API response · will retry
  in 4m»), compacts, runs hooks, starts a turn, or draws its spinner as
  «*»; nor while a Codex turn runs past a minute («(1m 2s • esc to
  interrupt)»).
- A `(send photo: …)` picture no longer arrives as a file after one dropped
  connection: a photo send that fails on the network is tried twice more
  (2 s, then 5 s later). Only a picture Telegram refuses goes as a document.
- A poll question with a remark after its «?» («Now or later? It stops 10
  sessions.») got no buttons, and its options none either: the question had
  to end the line. A «?» inside quotes, brackets or inline code still asks
  nothing.
- A voice call the bot ends itself (a restart, the 2-hour cap) no longer
  leaves the voice talking with no agent behind it: the voice first tells
  the user the call is over. Ending the relay never hung up the phone's
  line to OpenAI, so the voice went on answering «let me check». A client
  app can also hang up by itself: a relay call's poll now says
  `"call":"live"` or `"ended"`, and the offer lives as long as its call.
- A voice call's relay thread no longer stays on the server for good. Codex
  archives it with the call's whole text (everything said on both sides, plus
  the topic's recent conversation the voice started with); the bot now
  deletes it, with its history and log lines, 7 days after the call.
- Permission prompts from Claude Code 2.1.353 reach the topic again, including
  a hook's «Do you want to proceed?». That version draws the input box's
  labeled border under the dialog and moved «esc to cancel» to the end of the
  footer, so the bot saw no dialog and the prompt showed only in a live
  terminal.
- The context panel showed a session that compacts early as far fuller than
  it was: «280k of 1.0M» for 112k used. Claude Code now counts its percentage
  against where it compacts (400k for a 1M model by default), so the panel
  shows the real tokens and that point: «112k of 400k, then it compacts».
- A topic no longer goes silent while its agent runs `claude -p` from a job it
  sent to the background with `(cmd &)` or `nohup`. Such a job leaves the
  agent's process tree, so each `claude -p` in it took the topic over from the
  agent, and the agent's replies stopped reaching the chat.
- A topic now remembers its own conversations. Bringing an agent back (🔄,
  a dead window, `KIKUBOT_AUTO_RESUME_AGENTS` after a reboot) used to take
  the folder's newest session, which in a folder shared by several topics
  was often another topic's; it now takes the topic's own last one. The
  session picker lists the topic's conversations first, marked ⭐, and the
  ones other topics ran last.
- A renamed topic keeps its new name. Its agent's window and session took the
  name only while that window lived: the next one (🔄 on a dead window, a
  reboot, a new session) came back with the folder name, or a ➕/🌳 topic's
  old name, and 🔄 even renamed a live ➕/🌳 window back.
- A busy agent's status JSON over Telegram's size cap no longer loses its
  session actions: the edited-file list and other long lists go first.
- A Codex prompt with its newer key-hint footer («enter continue · esc skip»,
  e.g. its update prompt) is shown as a dialog again. A message typed into
  the update prompt picked the preselected «Update now», which quit Codex.
- A just-launched agent is no longer reported as stopped while its shell is
  still starting up.
- The first reply after a quiet minute or more no longer waits for a new
  connection to Telegram: the bot keeps one warm.

- A failed tmux read no longer reads as "every window is gone": the bot used
  to unbind a working agent's topic on one such read and kill its window 90 s
  later. tmux is driven through its CLI with short formats accepted only
  whole (libtmux dropped), and a live window that lost its topic goes back to
  it instead of being killed.
- 🔄 and `/restart` no longer stop an agent's background work without asking.
  Claude Code asks before quitting while shells or scheduled tasks run, with
  «Exit and stop tasks» preselected, and the restart used to press Enter
  there. It now cancels, lists that work in the topic and restarts only after
  «Restart and stop it». A restart that can't quit the agent no longer types
  the relaunch into it.
- A message to an agent that has quit (its window back at the shell) is no
  longer typed into the shell, where it would run as a command; the bot says
  so and points to `/restart`.
- A restart waits its turn safely: it refuses while the agent waits in a
  dialog (Enter would pick the highlighted answer), clears a leftover draft
  before `/exit`, refuses a second tap, and holds the agent's input until
  the new CLI is up, so a message can't land in the shell in between.
- An agent that dies right after an automatic revive is revived once per
  10 minutes instead of in a loop, and a session with no transcript to
  resume restarts clean instead of failing on `--resume`.
- Container agents: 🔄 and `/restart` check for a running turn, a dialog and
  background shells first; an old ▶️/🆕 offer no longer restarts an agent
  that is already back; `/kill` keeps the topic's binding like ⏹; a restart
  in progress is no longer mistaken for a dead sibling and revived over; a
  message that wakes an agent no longer answers its resume dialog.
- Text that ended in `;` lost it on the way to the agent: tmux read the
  trailing semicolon as its own command separator. Messages, chunks and keys
  are now typed exactly.
- The panel's «Wipe input» and the draft cleanup before a restart erased only
  up to the cursor, and a fresh session's input box (near the top of an empty
  screen) wasn't found at all; a leftover draft could ride along with the
  restart's `/exit` as a prompt. The box is now emptied whole and checked.
- A restart no longer types `/exit` into a pane whose agent already quit, and
  refuses rather than types when it can't read the pane.
- A 🔄 tap while the agent's screen couldn't be read raised an error and left
  the tap unanswered; it now says so.
- A container agent stopped with ⏹ and later started by its container (not by
  the bot) stayed marked as stopped, so its next real death was taken for a
  deliberate stop: no revive, no notice. Seeing it run now clears the mark.
- A long message (3800+ characters) that arrived as a single piece was lost:
  the bot held it for a second in case Telegram had split it, then cancelled
  its own delivery without a trace. It now reaches the agent.

## [0.1.0] — 2026-07-16

First tagged release — the feature set the public repo launched with.

### Core

- **Topic-based sessions**: one Telegram Forum topic = one binding = one agent
  session; tmux windows on the host or (opt-in) Claude Code inside docker
  containers.
- **Live delivery** of agent replies via transcript polling (hook-based
  session tracking, byte-offset incremental reads); MarkdownV2 with automatic
  plain-text fallback; long tables / box-art / code delivered out-of-band as
  images or file attachments.
- **Interactive prompts as screenshots** (AskUserQuestion, plan mode,
  permission prompts, sign-in menus, generic numbered menus) with an inline
  `↑ ↓ ⏎ Esc` keyboard; AskUserQuestion additionally surfaces its prose as
  text.
- **Agent panel** (`/screenshot`): live pane view with three tabs of key
  presses, everyday actions and session lifecycle (resume / new / restart /
  end), gated to what the bound agent's runtime actually supports.
- **Agent runtimes as a first-class axis**: Claude Code (default) and OpenAI
  Codex ship built-in; a runtime-tabbed session picker (tabs appear only for
  installed CLIs), per-topic runtime memory across window deaths, runtime-aware
  busy detection, `/diff` edit screenshots, image input (Codex native
  composer), history, `/esc`, and a CLI self-update canary. Adding a runtime
  is one `AgentRuntime` subclass — see `docs/adding-a-runtime.md`.
- **Worktree agents**: fork a repo into a `git worktree` + branch from a
  button, run a parallel agent (either runtime) in its own topic, with a
  two-tier teardown guard that never silently destroys unmerged work.
- **Voice**: inbound transcription (Deepgram → OpenAI fallback) and optional
  TTS replies (Gemini / ElevenLabs / OpenAI) with a `[chat]…[/chat]`
  text/voice interleave protocol.
- **Quality-of-life**: task pinning, 👍-to-confirm, 👀 read-acks, bilingual
  UI (ru/en, `/lang`), per-topic message queues with merging and a
  three-lane rate limiter tuned to Telegram's real limits.
- **Deployment**: two required env vars (`TELEGRAM_BOT_TOKEN`,
  `ALLOWED_USERS`), everything else optional with sane defaults; optional
  plugin packages for server-specific integrations; localhost task-injection
  socket (`CCBOT_INJECT_TOKEN`) with a hardened input sanitizer.

[0.1.0]: https://github.com/MrCryptoHat/ccbot/releases/tag/v0.1.0
