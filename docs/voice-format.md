# Voice calls (v1)

A client app can talk by voice to the agent of a topic. The phone sends a
WebRTC offer, Kiku Bot starts the call through Codex and hands back Codex's
answer. From then on audio goes between the phone and OpenAI directly, billed
to the ChatGPT plan Codex is signed in with. Codex's app-server attaches a
call to a thread (`thread/realtime/start`, transport `webrtc`, which needs no
API key on a ChatGPT login), so Codex must be installed and signed in even
for a Claude Code topic.

- **A Codex topic**: the call attaches to that topic's live session. The voice
  model passes requests to it and reads the answers back. The bot holds no
  part of the call.
- **A Claude Code topic**: the call runs on a relay, a hidden Codex session
  the bot starts for the call. Its one tool, «ask the agent», comes back to
  the bot. The bot types each request into the agent at once, as a message
  (an agent at work queues it, so a second request needn't wait for the
  first), posts it silently in the topic (🎙), and gives back the text the
  turn that took it ended with. The bot finds that turn in the transcript
  from where it ended when the request went in, so an older prompt with the
  same words can't pass for it; a request typed while the agent works joins
  its running turn. Requests the agent took together share one answer. One
  call per topic: calling again ends the call before; at most 4 relay calls
  at once. Interim texts reach the voice as they come, so
  it can say what the agent is doing. The voice starts the call knowing the
  topic's recent conversation (up to 10,000 characters) and gets every text
  the agent writes during the call as data to retell, so it answers what
  that already settles by itself and passes on only the rest. A turn the
  topic doesn't show (a quiet one, a no-reply) isn't passed on. An answer taking over 2 minutes is left
  to the topic. The bot keeps the relay's connection until the call closes,
  then archives the relay. An archived relay still holds the call's whole
  text (what the user said, the voice's replies, the opening note), so the
  bot deletes it through Codex 7 days after its last change. Ending the
  relay doesn't hang up the phone's line to OpenAI, so when the bot ends a
  call itself (it is stopping, or the call hit its 2-hour cap) it first asks
  the voice to tell the user the call is over. The relay adds a few seconds per request;
  `KIKUBOT_VOICE_RELAY_MODEL` picks a small fast Codex model for it.
- Other runtimes answer `no_voice`.

Draw the call button by the topic's status: `voice: true` in
[`status.v1.json`](agent-status-format.md#typed-core) means a call from it
goes through, `false` that it doesn't: the same rule the bot applies to the
call itself.

Everything goes through inline queries to the bot, so no public address is
needed: a bot at home behind a router serves calls too. Nothing is posted in
the topic. Requires inline mode
([agent-status-format.md](agent-status-format.md#turning-it-on)).

## 1. Offer: inline pieces

The SDP offer needs:

- a mic track and a data channel `oai-events` (the voice model's events:
  `session.started`, `output_transcript.added`, `turn.*`…);
- no wait for ICE gathering: OpenAI's side is ICE-lite with public
  addresses.

The payload is the SDP itself, or JSON `{"sdp": "v=0…", "style": "…"}` when
the user has set how the voice should speak. The client keeps that style, so
every bot gets the same one; up to 2,000 characters. The bot adds it to the
voice's opening note for any agent.

Encode the payload as the raw deflate of its UTF-8 bytes, then base64url
without `=` (Python reads it back with
`zlib.decompress(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)), -15)`).
Cut that string into n slices of at most 200 characters, n ≤ 24. A 1.4 KB
offer deflates to about 650 bytes, which makes 5 pieces. Send each slice as
an inline query:

```
voice <chat_id>:<thread_id> up <id> <i>/<n> <data>
```

- `id` is 10 characters `[a-z0-9]`, made up by the phone for this offer;
- `i` counts from 1;
- the bot joins the `data` values in order of `i`.

The unpacked payload must be at most 64 KB, and its SDP must start with
`v=0`.

Send every piece at once and resend the ones with no answer within 3 s: a
repeated piece is no error. Each piece is answered at once with the offer's
current state (below). A piece with a bad id, `i` or `n`, or `data` that is
too long or not base64url, gets `bad_offer` and leaves the offer as it was.
Two pieces that disagree fail the whole offer with `bad_offer`: the same `i`
with other `data`, or another `n` under the same id. A piece under an id
that another user or topic holds gets `no_offer`. An offer still missing
pieces a minute after its last one is forgotten.

Only a user in `ALLOWED_USERS` can start a call, and only in a topic where
their own agent runs in that `chat_id` (the same check as `status`).

## 2. Answer: inline query

Once every piece is in, the call starts. Read the outcome with

```
voice <chat_id>:<thread_id> <id>
```

Ask right after the pieces, then every 0.5 s until the state is final. A
repeated piece returns the same state, so it does as well. Answers are
`is_personal`, `cache_time=0`, and only the user who sent the offer gets
them. A query waits up to 1.5 s before answering `pending` or `no_offer`:
first for the offer's first piece (your query may reach the bot before it),
then for the start in flight.

The result is an article `voice.v1.json`; its `message_text` is one of:

```json
{"v":1,"state":"pending"}
{"v":1,"ok":true,"sdp":"v=0\r\n…"}
{"v":1,"ok":true,"sdp":"v=0\r\n…","call":"live"}
{"v":1,"ok":true,"call":"ended"}
{"v":1,"ok":false,"error":"no_voice"}
```

`call` comes only with a relay call, the one kind the bot holds: `live`
while it does, `ended` for a minute after it no longer does (see
[The call](#3-the-call)). Such an offer is kept for as long as its call is
live, not just a minute.

An answer SDP over one message (4000 UTF-16 units) comes in parts, as in
[Screen](agent-status-format.md#screen): `voice.v1.json` carries
`{"v":1,"ok":true,"parts":N}` and articles `voice.1` … `voice.N` carry
`{"d":"…"}` pieces; join the `d` values in order. Answers are usually
about 1.5 KB and fit one message.

| `error` | Meaning |
|---|---|
| `no_offer` | this bot has no such offer from you: another bot serves the group, the ids are wrong, or it was forgotten (a minute after the answer was ready, or a minute after the last piece of an offer that never completed) |
| `no_agent` | the topic has no live agent session of yours in that group |
| `no_voice` | the topic's agent can't take calls (neither Codex nor Claude Code), or Codex isn't installed |
| `bad_offer` | a malformed piece, pieces that disagree, or a payload that isn't an SDP offer (or the JSON with one and a style of at most 2,000 characters) of at most 64 KB once unpacked |
| `busy` | another call is starting; the bot starts one at a time |
| `timeout` | no answer from Codex within 30 s |
| `no_codex` | Codex is installed but its background service isn't running on that machine (`codex app-server daemon start` starts it). `voice: true` in the status doesn't check for this |
| `failed` | Codex refused or its protocol changed (the bot's log says which) |

## 3. The call

Set the answer as the remote description. The call ends when the phone closes
its peer connection. It also ends if the Codex daemon restarts (Codex updates
itself), or for a relay after 2 hours.

Ending a relay doesn't hang up the phone's line to OpenAI: the voice talks on
with no agent behind it. The bot has it say goodbye first, but only the phone
can hang up, and `oai-events` carries no text of what the bot adds: a relay
call's channel speaks Codex's own protocol (`session.started`,
`turn.created`/`turn.done`, `delegation.*`, `session.context.appended`,
`session.usage.updated`, transcripts), and an added item shows only as
`{"type":"session.context.appended","start_ms":…,"end_ms":…}`. So for a relay
call (`call` in the answer):

- On each `session.context.appended`, poll the offer as above.
- `"call":"ended"`, or `no_offer` (a restarted bot no longer knows the call):
  hang up after the voice's next `turn.done` with `turn.role` `assistant`
  (the goodbye), or after 10 s at most. A call the bot ends reads `ended`
  before its goodbye is added, so the poll it triggers already says so.
- No answer to the poll (the bot is restarting): ask again a few seconds
  later; that alone is no reason to hang up.

The user can end any call by voice. The phone hangs up when the user's turn
(`turn.done` with `turn.role` `user`, the whole utterance in
`turn.transcript`) ends with one of these phrases, followed by at most two
more words: «отбой», «конец связи», «положи трубку», «клади трубку»,
«заканчиваем разговор», «заверши звонок», «завершай звонок». Matching is
lowercase, reads ё as е and ignores punctuation. The voice's note
(`HANG_UP_PHRASES`) tells it to answer those phrases with a short goodbye
and to pass nothing on. The client owns the list. A change there changes
the note too.

Through a Codex topic the voice has the whole power of that session, with the
same sandbox and permissions as typing into the topic. Through a relay it has
what a message to the agent has. The relay itself is read-only and told to
use nothing but its tool: Codex can't take its own tools away from a thread
that runs a call. Whatever the agent answers during a call is read by
OpenAI's voice model.

What the voice model knows: Codex gives it the session's recent turns and a
map of the machine. The bot adds a note on whose voice it is: the agent's
name, the machine (`KIKUBOT_HOST_NAME`) and the folder. Without the note,
asked where it runs, the model answered by itself as a generic cloud
assistant, and the call felt like a fresh session.

With `KIKUBOT_VOICE_LANGUAGE` set (a language by name, `English`), the note
also tells the voice to stay silent on speech in any other language: that is
someone beside the user, not a request. It holds for every agent of that bot.
Unset, the voice answers any language.

## An agent's own instructions for its voice

A file `.kikubot/voice.md` in the agent's folder (a container agent: in its
workspace) holds what its voice should know: how to say things, what not to
read aloud, its tone. The bot reads up to 2,000 characters of it at the start
of each call and adds it to the voice's opening note. The user's style from
the client comes after it, since that is about manner and the same for every
agent. The agent's own `CLAUDE.md` is for its work and doesn't reach the
voice.

The agent learns about calls from the call itself, not from its standing
instructions: a Claude Code agent from a hint before the call's first
request, a Codex session from the call's start instructions. Either says to
answer short and speakable and where the voice file lives; a new call says it
again, so it outlives a compaction.

## Notes for maintainers

The realtime methods are experimental in Codex's protocol. When calls break
after a Codex update, the bot log names the Codex build and the realtime
events it saw; compare `codex app-server generate-json-schema --experimental`
for `thread/realtime/*` and `DynamicToolSpec`. Code: `codex_voice.py`,
`handlers/voice_call.py`, `handlers/voice_relay.py`.
Verified on Codex 0.179.0.
