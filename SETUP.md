# Setup

A first-run walkthrough for a fresh install. The bot bridges Telegram Forum
**topics** to terminal AI-agent sessions running in **tmux** — Claude Code
first-class, OpenAI Codex built-in (step 1 below), other CLIs pluggable — so
all you need is a Linux/macOS host with tmux, the `claude` CLI, and `uv`.

## 1. Prerequisites

On macOS all of these come from Homebrew in one line — `brew install tmux uv`
(add `ffmpeg` for voice, `codex` for the Codex tab); the `claude` CLI has its
own installer. Then read the macOS notes in step 8 before wiring autostart.

- **tmux** — `tmux -V` should print a version.
- **Claude Code** — the `claude` CLI on your `PATH`
  (install: https://claude.com/claude-code). Run `claude` once and complete
  the sign-in before the first session — otherwise the first topic you open
  will greet you with an OAuth screen (the bot detects it and sends you the
  sign-in link, so it's recoverable, but logging in beforehand is smoother).
- **uv** — https://docs.astral.sh/uv/ (installs Python + deps).
- **ffmpeg** — only if you want Gemini voice replies (PCM→OGG); skip otherwise.
- **Codex CLI** *(optional)* — install OpenAI's `codex` if you also want topics
  running Codex: the session picker then shows a Codex tab automatically
  (no config needed; see the AGENT RUNTIMES section of `.env.example` for
  tuning). Without the binary the tab simply never appears. A fresh Codex
  window opens on its own sign-in menu — the bot detects it and walks you
  through with nav buttons and the device-code link.

## 2. Create the bot and enable topics

1. Message [@BotFather](https://t.me/BotFather) → `/newbot` → copy the **token**.
2. Create a Telegram **group**, then enable **Topics** in the group settings
   (Manage group → Topics). The bot works only in topic (forum) mode.
   ⚠️ Anyone you add to this group can **read** all agent output — code, pane
   screenshots, sent files. `ALLOWED_USERS` restricts who can *control* the
   bot, not who can see. Keep the group private; don't publish an invite link.
3. Add your bot to the group and make it an **admin** (needed to read topics
   and — for the 👍-to-confirm feature — to receive reactions). Grant the
   **Pin messages** and **Delete messages** rights too: task pinning (on by
   default, `/pin`) pins big task messages and cleans up its own «pinned a
   message» service lines. Without the rights it degrades to log warnings.
4. Get your own numeric Telegram user id (e.g. via
   [@userinfobot](https://t.me/userinfobot)) — that's `ALLOWED_USERS`.

## 3. Install

```bash
git clone https://github.com/MrCryptoHat/kikubot.git
cd kikubot
uv sync
```

## 4. Configure

```bash
cp .env.example .env      # then edit .env
```

Set the two required values:

```ini
TELEGRAM_BOT_TOKEN=123456:ABC-your-token
ALLOWED_USERS=123456789
```

Everything else in `.env.example` is optional — almost all of it off by
default (the on-by-default exceptions: 👍-to-confirm, 👀 read-ack reactions,
task pinning and rich-message rendering; each has an env switch documented
there). Add a voice
key (Deepgram/OpenAI/Gemini/ElevenLabs) if you want speech; leave the whole
**SERVER-SPECIFIC** section blank — it wires into one particular server's
extra infra and does nothing unless configured.

Set `KIKUBOT_DEFAULT_LANG=ru` if you'd rather the bot's own UI be in Russian
(default is English; a `/lang` switch is available at runtime either way).

On a headless VPS with no terminal to approve tool permissions you may want
`CLAUDE_COMMAND=claude --dangerously-skip-permissions`. **Understand the
trade-off first**: the agent then runs shell commands and edits files without
asking — only do this on a host where that's acceptable.

## 5. Install the session-tracking hook

```bash
uv run kikubot hook --install
```

This adds a `SessionStart` hook to `~/.claude/settings.json` so the bot can map
each tmux window to its Claude session (survives `/clear` and restarts). Or add
it manually to `~/.claude/settings.json`:

```json
{ "hooks": { "SessionStart": [ { "hooks": [{ "type": "command", "command": "kikubot hook", "timeout": 5 }] } ] } }
```

(If you later remove kikubot, run `uv run kikubot hook --uninstall` **before**
deleting the checkout, otherwise every future Claude Code session will keep
invoking a hook whose binary no longer exists.)

## 6. Run

```bash
./scripts/restart.sh      # creates the tmux session and launches the bot
```

`restart.sh` is idempotent: it stops any running instance, (re)creates the
`kikubot` tmux session/window, and starts the bot. Re-run it after code changes.
To run in the foreground instead: `uv run kikubot`.

## 7. First session

1. In your group, create a **new topic** (name it after a project dir, e.g.
   `myproject`, and if `~/projects/myproject` or `~/agents/myproject` exists it
   auto-binds; otherwise a directory browser appears).
2. Send any message in the topic.
3. Pick the project directory (and resume an existing Claude session or start
   fresh). A tmux window is created, `claude` launches, and your message is
   forwarded.
4. From then on, text/voice in that topic goes to Claude; its replies come
   back to the topic. Closing the topic kills the window.
5. Type `/` in the topic for the command list: `/agent` opens the control
   panel (live terminal screenshot, keys, restart…), `/server` the server
   summary.

## 8. Start on boot (optional)

`restart.sh` is idempotent and self-healing, so on **Linux** the simplest
autostart is a `@reboot` cron entry (run `crontab -e`):

```cron
@reboot sleep 10 && /home/YOU/kikubot/scripts/restart.sh >> /tmp/kikubot-boot.log 2>&1
```

(The `sleep` gives the network a moment to come up.) Without this, the bot
stays down after a server reboot until you run `restart.sh` by hand.

On **macOS** use launchd instead — cron there is a compatibility shim that
additionally needs Full Disk Access to run reliably. A ready plist ships in
`scripts/com.kikubot.bot.plist`:

```bash
sed "s|BOT_DIR_PLACEHOLDER|$PWD|g" scripts/com.kikubot.bot.plist \
  > ~/Library/LaunchAgents/com.kikubot.bot.plist
launchctl load ~/Library/LaunchAgents/com.kikubot.bot.plist
```

It is a LaunchAgent, so it starts at **login**, not at boot, and runs as you
with your keychain — which is what the agents in the panes need. It also sets
`PATH` explicitly: launchd does not read your shell profile, so without that
the bot starts but can't find `uv`, `tmux` or `claude`.

Installed the plist before it had `ProcessType`? Everything under tmux runs at
a lowered CPU priority, builds several times slower. Install the current one;
it takes effect once the tmux server itself is started anew by it (the next
login does that), not on `restart.sh`. That closes every agent window: set
`KIKUBOT_AUTO_RESUME_AGENTS=true` first and each topic comes back on its own
session.

### macOS notes

- **A laptop that sleeps is a bot that stops.** Closing the lid suspends the
  process and topics go unanswered until it wakes. `caffeinate -s` (or Energy
  Saver settings) if you need it reachable around the clock.
- **File-access prompts are inherited.** macOS attributes a process's access
  to Documents/Desktop/Photos to whatever started it, and everything under
  tmux inherits from whoever started the tmux server. Starting it from launchd
  gives agents no inherited grants — the conservative default. Start the
  server by hand from a terminal that already holds broad access and the
  agents inherit that too.
- **Anyone in the group reads everything the agents print**, on any platform;
  `ALLOWED_USERS` gates who can *control* the bot, not who can see. On a
  personal Mac that group is a live view of your home directory: keep it
  private, and remember your Telegram account is now a key to this machine —
  turn on its two-step verification.

## Troubleshooting

- **Bot doesn't respond** — confirm it's an admin in the group and your id is
  in `ALLOWED_USERS`. Check the pane: `tmux attach -t kikubot`.
- **Messages go out, but no replies come back** — the `SessionStart` hook is
  probably missing (step 5): run `uv run kikubot hook --install` and restart the
  agent's session. The bot also warns about this at startup (log) and in the
  topic when it detects the hook is absent.
- **No directory browser / auto-bind** — the topic must be created while the
  bot is online; a topic renamed after creation falls back to the browser on
  first message.
- **Voice not transcribed** — set `DEEPGRAM_API_KEY` or `OPENAI_API_KEY`.
- **Logs** — `tmux capture-pane -t kikubot:__main__ -p | tail -50`, or raise
  `KIKUBOT_LOG_LEVEL=DEBUG`.
