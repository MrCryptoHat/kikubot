---
paths:
  - "src/kikubot/handlers/siblings.py"
  - "src/kikubot/handlers/agent_delete.py"
  - "src/kikubot/handlers/agent_restart.py"
  - "src/kikubot/docker_driver.py"
  - "tests/**siblings**"
---

# Sibling agents — a second agent on the SAME files

➕ next to 🌳. A worktree agent forks a repo (own branch + dir); a sibling
shares the parent's files verbatim and only gets its own session and topic.
Tmux parent → another window on the same cwd (plain `@<id>`, no new
machinery). Docker parent → another Claude Code **in the same container**:
binding `docker:<agent>/<slug>`, tmux session `claude-<slug>`, agent name
`<agent>-<slug>`. The topic's title is built in `topic_titles.py`: a client
app groups topics by it, so a new title shape goes through there.

## The container contract (works on an unmodified image)

- **`tmux new-session -e AGENT_NAME=<agent>/<slug>`** — the tmux *server* is
  already running, so `docker exec -e` never reaches the new process; only
  tmux's per-session env does. A hook keying off `AGENT_NAME` then writes the
  sub's own session_map key.
- **`claude --session-id <uuid>`** — kikubot picks the id up front and records it
  immediately, so a sibling is trackable from its first second. Both live in
  `session_manager.start_docker_agent`, the one launcher shared by provisioning
  and restart — don't re-issue `start_session` from a call site or the two
  drift.
- **A hook that hardcodes its agent name is REFUSED, not tolerated.**
  `_hook_names_the_sibling` watches the map right after the start: parent's key
  carrying the sibling's pinned id ⇒ that hook reports every future session of
  the sibling (its first `/clear`!) as the parent's, so provisioning rolls back
  with an explanation. `_session_id_taken_by_other` only catches the *first*
  such claim — a fresh id kikubot never pinned has nothing to be compared against,
  which is exactly why the refusal exists.
- **Only keys kikubot already knows are ingested** (`_owns_map_key`): the agent's
  own binding, plus sub-agents that exist in `window_states`/bindings. kikubot is
  the only thing that creates a sibling, so an unknown sub key is a container
  inventing rows — and since docker rows skip the stale sweep, they would
  accumulate, keep dead sessions in the monitor, and resurrect torn-down
  siblings. Session ids from that file are validated too (they end up in a
  transcript path).

## Docker window_states are never reaped by session_map absence (except…)

A container hook typically rewrites its file with a single key, so any given
read shows only whichever session started last — absence proves nothing. Hence
`load_session_map` skips docker rows in its stale sweep, and the monitor takes
its docker half from `session_manager.docker_session_map()` (i.e. window_states)
instead of re-reading the files. Rows go away on teardown, via
`forget_binding` — plus one exception the sweep keeps: a row whose agent is no
longer in the config (dropped from `DOCKER_AGENTS`) has nothing left to own it
and would otherwise sit in state.json forever, its session ids still counted
active by the monitor every tick.

A dead sibling is invisible from the outside — its container is healthy, only
its tmux session is gone (a `docker restart` recreates the entrypoint's agent
and none of the siblings) — so `status_polling._notify_dead_sibling` acts on
the failed pane capture. Which way depends on WHY it is dead, and that is
recorded, not guessed: a deliberate stop (⏹, or `POST /stop` on the inject
socket — both `session_manager.stop_docker_agent`) lands in the persisted
`stopped_docker_agents` and stays down and silent until something starts it
(`start_docker_agent` clears the mark, and so does the 1 s poll seeing it run:
`note_docker_agent_running`, for a session the container started itself). Anything else died with its container:
with `KIKUBOT_AUTO_RESUME_AGENTS` it is relaunched silently on its own last
session (one try per `AUTO_REVIVE_RETRY`; nothing is said while the container
itself is still down), and a message to a not-running agent wakes it and is
delivered (`agent_restart.wake_docker_agent`). **Never mark a stop by editing
state.json from outside** — the running bot rewrites it; `/stop` exists for
that. Without the flag, or when a revive fails or no session is known, the
topic gets one message. That message **carries the
way back with it** (`agent_restart.offer_docker_revive`: ▶️ continue the
conversation it died in, 🆕 start clean, 📋 pick an earlier one): pointing at
«🔄 Restart in the 👾 panel» was a dead end, because the panel is built from a
pane capture — exactly what a dead agent can't give — so every route out of
the topic was closed and the only "fix" was deleting a topic full of the
user's files (operator report 2026-09-13). The same offer answers a message
that couldn't be delivered (`delivery.report_delivery_failure`, shared by text
and media) and a 👾 tap. `revive_docker_agent` never touches the binding or
the topic — it restarts the in-container session, pinning the resumed id so
the monitor reads the conversation the user picked. Candidates come from
`session_manager.list_agent_sessions` (the CONTAINER's claude-home, not the
host's) minus `session_ids_of_other_bindings`: one claude-home is shared by
the parent and every sibling, and two agents resuming one transcript would
mirror it into two topics.

## tmux targets must be exact

`-t claude` prefix-matches `claude-<slug>` once the main session is gone (tmux
falls back to prefix, then fnmatch) — it would report a dead agent alive and
aim keys at a sibling's pane. `docker_driver` addresses sessions as `=name`
and panes as `=name:` (a pane target rejects a bare `=name`).

## Lifecycle asymmetry — the thing to not "unify"

A configured docker agent outlives its topic (its lifecycle is the
container's); a sibling is kikubot-created and dies with its topic —
`teardown_sibling` kills `claude-<slug>` on close/delete, since nothing else
could ever reach that session again. `⏹ End session` still only kills, keeping
the binding so 🔄 can revive it. Sub display names are kikubot's (the hook
reports the raw binding as `window_name`, a routing key, not a label).

**➕ provisions a topic, not an agent** (tmux parent): the topic gets the parent's cwd in `thread_directory_memory` — without a runtime — plus the `sub_agent_topics` flag, and its first message opens the session picker. Inheriting the parent's CLI was the old behaviour and removed the point of a sibling: the same files under a different model (operator request 2026-09-04). A DOCKER parent keeps the immediate provision — the container runs one CLI, so there is nothing to pick.

➕ is hidden on worktree topics (`can_offer_sibling`): the worktree teardown
removes the directory, which would strand a sibling running inside it — bound,
so the orphan janitor never reaps it. Fork another worktree with 🌳 instead.

The panel's 🗑 (`handlers/agent_delete.py`) deletes agent **and** topic, and is
offered **only for extras** — `session_manager.can_delete_agent`: a docker
sub-agent (self-identifying from `docker:<agent>/<slug>`) or a tmux sibling,
flagged at provision time in `sub_agent_topics` (`mark_sub_agent_topic`; a
tmux sibling is otherwise an ordinary topic with nothing to tell it apart —
the topic's ➕ name is not readable by kikubot). A **main topic gets no 🗑 at
all**: it holds the project's whole history, and one stray tap used to destroy
both it and the session. Both taps in `agent_delete` re-check the predicate,
because a panel scrolled back to from before the gate still carries the
button. The teardown itself reuses `purge_deleted_topic`, so each kind loses
exactly what that path already kills, and the confirm copy is per-kind for the
same reason. Worktree topics keep their own 🗑: only that flow weighs unmerged
git work before destroying anything.
