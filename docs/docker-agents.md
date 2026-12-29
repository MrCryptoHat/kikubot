# Docker agents (advanced)

Route a Telegram topic to a Claude Code instance running **inside a Docker
container** instead of a host tmux window. This is an advanced,
bring-your-own-container feature: kikubot ships no image and doesn't manage the
container's lifecycle — it only *drives* a container you run yourself. If you
just want several parallel sessions, plain tmux topics (and worktree agents)
need none of this.

## How kikubot drives a container

For a topic bound to `docker:<agent>`, every keystroke and pane capture goes
through:

```
docker exec -e TERM=xterm-256color <container> tmux send-keys / capture-pane -t claude ...
```

So the contract is small, but strict:

1. **The container runs a tmux session named exactly `claude`** with one
   long-lived Claude Code process in it. Your entrypoint creates it, e.g.:

   ```sh
   tmux new-session -d -s claude -c /workspace \
       "claude --dangerously-skip-permissions"
   ```

   ⚠️ Note on `/restart` from Telegram: it does **not** re-run your
   entrypoint's command — it always launches
   `claude --dangerously-skip-permissions [--resume <id>]`
   (`docker_driver.start_session`'s built-in default). If your entrypoint
   deliberately runs plain `claude` (with permission prompts), a Telegram
   restart currently loses that choice — keep it in mind until a per-agent
   command override exists.

2. **The agent's working directory is `/workspace`**, bind-mounted from the
   host. Hard expectation, not a convention: the `(send file: …)` / `(send photo: …)` path
   whitelist accepts **only** `/workspace/*` from a docker agent, and inbound
   photos/documents are saved to `<workspace>/.inbox/` on the host and
   referenced as `/workspace/.inbox/...` in the marker.

3. **Claude Code's home (`~/.claude` in the container) is bind-mounted to the
   host** so the session monitor can read transcripts: it scans
   `<claude_home>/projects/*.jsonl` on the **host** side. Log in once
   (`docker exec -it <ctn> claude`) and the credentials persist in that mount.

4. **A `SessionStart` hook inside the container writes the agent's
   session map** into a bind-mounted host **directory**, keyed by the binding
   value (`docker:<agent>` — the key *is* the binding). Without it the monitor
   never learns the session id and replies won't be delivered.

   ⚠ **Mount the directory, never the map file itself.** A file bind-mount is
   pinned to the inode, so any host-side write that *replaces* the file
   (atomic tmp+rename, an editor, a backup restore) leaves the container
   writing into an orphaned inode while kikubot keeps reading a frozen copy.
   Nothing looks broken — the container is healthy, the hook succeeds, the
   agent just stops being heard from.

   Minimal example (container-side, requires `jq`; `/ipc` bind-mounted from
   the host as a directory):

   ```sh
   #!/bin/sh
   # /usr/local/bin/kikubot-session-hook — SessionStart hook
   # AGENT_NAME comes from the container env; kikubot overrides it per tmux
   # session so sibling agents (below) write their own key, not this one.
   payload=$(cat)
   sid=$(printf '%s' "$payload" | jq -r .session_id)
   cwd=$(printf '%s' "$payload" | jq -r .cwd)
   name=${AGENT_NAME:-assistant}
   map=/ipc/session-map.json
   # MERGE under a lock — never write the file with only your own key. The
   # map is shared by the main agent and every sibling: a hook that replaces
   # it erases the others' rows, and an entrypoint that reads its own row
   # back to `--resume` then starts the main agent with a blank conversation.
   (
     flock 9
     old=$(cat "$map" 2>/dev/null); [ -n "$old" ] || old='{}'
     printf '%s' "$old" | jq --arg name "$name" --arg sid "$sid" --arg cwd "$cwd" \
       '(if type == "object" then . else {} end)
        + {("docker:" + $name): {session_id:$sid, cwd:$cwd, window_name:$name}}' \
       > "$map.tmp" && mv "$map.tmp" "$map"
   ) 9> /tmp/kikubot-session-map.lock
   ```

   The host-side hook (`kikubot hook`) also briefs the starting session on the
   `(send file: …)` / `(send photo: …)` protocol — nothing in Claude Code hints
   at those markers, so an agent that was never told about them answers "I saved
   it to /tmp/report.pdf" and no attachment is ever sent. It teaches
   `(save link: …)` / `(drop link: …)` too, which keep the project's
   [permanent links](agent-status-format.md#links). It also tells the
   session to put what the reader will copy (an address, a phone number) in
   inline code, which a tap in Telegram copies whole. A container hook is your own script, so add
   the same briefing to it — print it on stdout as SessionStart context (mind
   the `/workspace` whitelist, which is stricter than the host's):

   ```sh
   jq -n --arg ctx 'Your replies are relayed to a Telegram topic. Put anything
   the reader will paste elsewhere as is (an address, a phone number, a reservation
   number) in inline code, label outside: one tap copies it. To deliver a
   file, put the marker `(send file: /workspace/<path>)` in your reply text —
   absolute, under /workspace, under 50 MB, and the file must still exist.
   kikubot uploads it as a document and strips the marker. For an image to look
   at in the chat, `(send photo: /workspace/<path>)` shows it inline instead
   (JPEG, PNG or WebP up to 10 MB; Telegram recompresses it). One marker per
   file. A marker inside backticks or a code block is shown, not sent. Naming
   a path without a marker sends nothing. A permanent link the reader will open
   again goes on its own line as `(save link: <url> | <title> | <short note>)`:
   the chat shows it as a link and it stays in the list of links;
   `(drop link: <url>)` removes one. Put markers in the final reply of the turn:
   text between tool calls may never reach the chat. No temporary previews, sign-in links or
   addresses with a password or token.' \
     '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $ctx}}'
   ```

   A topic's role (`/role`) reaches a container the same way. The bot keeps
   `topic-roles.json` beside the session map, in the directory the container
   already mounts: one entry per binding of this container whose topic has a
   role, `{"context": "<text to add>", "resume_only": <bool>}`. `resume_only`
   marks a removed role, which only a resumed or compacted conversation needs
   to hear about. The bot writes the file and never reads it back. To pass it
   on, hold the briefing above in `$brief` and end the hook with:

   ```sh
   source=$(printf '%s' "$payload" | jq -r '.source // ""')
   role=$(jq -r --arg k "docker:$name" --arg s "$source" \
     '.[$k] // empty
      | select((.resume_only | not) or $s == "resume" or $s == "compact")
      | .context' "$(dirname "$map")/topic-roles.json" 2>/dev/null)
   [ -n "$role" ] && brief=$(printf '%s\n\n%s' "$brief" "$role")
   jq -n --arg ctx "$brief" \
     '{hookSpecificOutput: {hookEventName: "SessionStart", additionalContext: $ctx}}'
   ```

   registered in the container's `~/.claude/settings.json`:

   ```json
   { "hooks": { "SessionStart": [ { "hooks": [
     { "type": "command", "command": "/usr/local/bin/kikubot-session-hook", "timeout": 30 }
   ] } ] } }
   ```

   Keep the timeout generous: the hook's output (the brief and the topic's
   role) reaches the session only if it finishes in time, and a cancelled
   hook drops both without a word.

   **The agent's questions as data** (optional): a second hook, on
   PreToolUse and PostToolUse of `AskUserQuestion`, keeps the pending
   question in `asks/<session_id>.json` beside the session map, so the
   topic's question gets answer buttons and a client gets it as data
   ([agent-status-format.md](agent-status-format.md#ask)). The bot reads the
   file as untrusted input (size and shape checked) and only while the
   question is on the agent's screen. With `$map` the session map path, as
   above:

   ```sh
   payload=$(cat)
   dir="$(dirname "$map")/asks"
   sid=$(printf '%s' "$payload" | jq -r '.session_id // empty')
   id=$(printf '%s' "$payload" | jq -r '.tool_use_id // empty')
   case "$sid" in ""|*[!0-9A-Fa-f-]*) exit 0 ;; esac
   case "$id" in ""|*[!A-Za-z0-9_-]*) exit 0 ;; esac
   if [ "$(printf '%s' "$payload" | jq -r '.hook_event_name')" = PreToolUse ]; then
     mkdir -p "$dir" &&
       printf '%s' "$payload" | jq -c '{id: .tool_use_id, questions: .tool_input.questions}' \
         > "$dir/.$sid.tmp" && mv "$dir/.$sid.tmp" "$dir/$sid.json"
   elif [ "$(jq -r '.id' "$dir/$sid.json" 2>/dev/null)" = "$id" ]; then
     rm -f "$dir/$sid.json"
   fi
   ```

   registered next to the SessionStart one (it prints nothing: a PreToolUse
   hook's output is its answer to Claude Code):

   ```json
   { "hooks": {
     "PreToolUse": [ { "matcher": "AskUserQuestion", "hooks": [
       { "type": "command", "command": "/usr/local/bin/kikubot-ask-hook", "timeout": 5 } ] } ],
     "PostToolUse": [ { "matcher": "AskUserQuestion", "hooks": [
       { "type": "command", "command": "/usr/local/bin/kikubot-ask-hook", "timeout": 5 } ] } ]
   } }
   ```

## Host-side configuration

```ini
DOCKER_AGENTS_ENABLED=true
DOCKER_AGENTS=assistant
```

Per-agent paths default to the layout below; override any of them with
`DOCKER_AGENT_<NAME>_{CONTAINER,WORKSPACE,CLAUDE_HOME,IPC,SESSION_MAP,VNC_URL}`.
`DOCKER_AGENT_<NAME>_HOST_ACCOUNT=true` declares that the container's Claude
Code is signed in to the same account as the host, so the agent's status card
shows the host's usage limits (they belong to the account). Off by default: a
container is assumed to have its own login, and kikubot never reads the
container's own files to decide it. Effort and other settings stay off for
docker agents either way, since the container has its own claude-home.

| Setting     | Default host path                          | Container side          |
| ----------- | ------------------------------------------ | ----------------------- |
| container   | `<name>` (container name)                  | —                       |
| workspace   | `~/agents/<name>`                          | `/workspace`            |
| claude_home | `~/.local/share/<name>/claude-home`        | `~/.claude`             |
| session_map | `~/.local/share/<name>/hostmap/session-map.json` | wherever your hook writes (e.g. `/ipc/session-map.json`) |
| ipc         | `~/.local/share/<name>/ipc`                | `/ipc` (optional — live browser dashboard) |

**Upgrading from before 2026-08-16:** the `session_map` default used to be
`~/.local/share/<name>/session-map.json` (no `hostmap/`). Either move the file
into `hostmap/` and switch the container to mounting that directory, or pin the
old path with `DOCKER_AGENT_<NAME>_SESSION_MAP`. kikubot does **not** fall back to
the old path — an unmigrated agent goes quiet without an error.

A matching `docker run` skeleton:

```bash
docker run -d --name assistant \
  -v ~/agents/assistant:/workspace \
  -v ~/.local/share/assistant/claude-home:/root/.claude \
  -v ~/.local/share/assistant/hostmap:/host \
  -v ~/.local/share/assistant/ipc:/ipc \
  your-claude-image
```

(that hook writes `/host/session-map.json`; point it at the ipc mount instead
with `DOCKER_AGENT_ASSISTANT_SESSION_MAP=~/.local/share/assistant/ipc/session-map.json`
if you'd rather keep one mount.)

## Binding a topic

- Create a topic **named after the agent** while kikubot is online — it
  auto-binds (`forum_topic_created` name match), or
- run `/bind <agent>` in any topic.

Docker bindings survive kikubot/tmux restarts verbatim (no window id to go
stale); their lifecycle is the container's. `/restart` from the agent panel
kills and recreates the in-container tmux session, resuming the current
Claude session.

## Sibling agents in one container

The agent panel's ➕ button starts **another** Claude Code beside the current
one, in the same container, on the same `/workspace` — a second pair of hands
on the same files, in its own Telegram topic. Naming a sibling `notes` under
agent `assistant` gives:

| | |
| --- | --- |
| binding | `docker:assistant/notes` |
| topic | `➕ assistant-notes` |
| in-container tmux session | `claude-notes` |
| workspace, claude-home, session-map path | the parent agent's (shared) |

kikubot creates it with the equivalent of

```sh
docker exec <ctn> tmux new-session -d -s claude-notes -e AGENT_NAME=assistant/notes \
    -c /workspace "claude --dangerously-skip-permissions --session-id <uuid>"
```

Two details make this work with an unmodified container:

- **`-e AGENT_NAME=...`** — the tmux *server* is already running, so `docker
  exec -e` would not reach the new process; tmux's per-session environment
  does. A hook that keys off `AGENT_NAME` (as above) therefore writes
  `docker:assistant/notes` on its own. (Needs tmux ≥ 3.2 in the image for
  `new-session -e`; on an older tmux the sibling simply fails to start.)
- **`--session-id <uuid>`** — kikubot picks the session id up front, so the
  sibling is tracked from its first second, with no wait on the hook.

**Your hook must key off `AGENT_NAME`** for siblings to work. One that
hardcodes its agent name reports the sibling's *every* session — its first
`/clear` above all — under the parent's key, which would silently re-point the
parent's topic at its child's transcript. kikubot checks for this right after
starting a sibling: if the hook answers with the parent's key, the sibling is
stopped and its topic removed again, and you get told to fix the hook instead
of inheriting a trap. (Merging into the existing JSON rather than overwriting
is also worth doing — kikubot tolerates the single-key rewrite, but the file then
only ever shows whichever agent started last.)

Lifecycle: unlike the container's own agent (which outlives its topic — that's
the container's job), a sibling is kikubot-created and dies with its topic. Close
the topic, delete it, or hit 🗑 in the panel and its `claude-<slug>` session is
killed; `⏹ Завершить` leaves the binding so `🔄 Перезапуск` can revive it.
Siblings show up in `/status` beside the configured agents.

For parallel work on a **git repo** where the agents must not step on each
other's edits, use 🌳 worktree agents instead — each gets its own branch and
directory.

## Notes

- The image needs `tmux`, the `claude` CLI, and (for the hook example) `jq`.
- Some deployments layer optional plugins on top of docker agents (rclone
  remounts that restart agents, live browser dashboards on the `ipc` mount) —
  those ship in separate plugin packages, not in this repo; the core seams
  they use are `ipc_dir` and per-agent `vnc_url`.
