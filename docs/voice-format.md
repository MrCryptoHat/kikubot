# Voice calls (v1)

A client app can talk by voice to the agent of a topic whose agent runs Codex.
The phone sends a WebRTC offer, Kiku Bot attaches it to that topic's live Codex
session and hands back Codex's answer. From then on audio goes between the
phone and OpenAI directly, billed to the ChatGPT plan Codex is signed in with.
The voice model passes questions to that Codex session itself and reads the
answers back. The bot holds no part of the call.

Only Codex sessions take calls: its app-server attaches a call to a thread
(`thread/realtime/start`, transport `webrtc`, which needs no API key on a
ChatGPT login). A Claude Code topic answers `no_voice`.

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

Encode it as the raw deflate of its UTF-8 bytes, then base64url without `=`
(Python reads it back with
`zlib.decompress(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)), -15)`).
Cut that string into n slices of at most 200 characters, n ≤ 16. A 1.4 KB
offer deflates to about 650 bytes, which makes 5 pieces. Send each slice as
an inline query:

```
voice <chat_id>:<thread_id> up <id> <i>/<n> <data>
```

- `id` is 10 characters `[a-z0-9]`, made up by the phone for this offer;
- `i` counts from 1;
- the bot joins the `data` values in order of `i`.

The unpacked offer must start with `v=0` and be at most 64 KB.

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
{"v":1,"ok":false,"error":"no_voice"}
```

An answer SDP over one message (4000 UTF-16 units) comes in parts, as in
[Screen](agent-status-format.md#screen): `voice.v1.json` carries
`{"v":1,"ok":true,"parts":N}` and articles `voice.1` … `voice.N` carry
`{"d":"…"}` pieces; join the `d` values in order. Answers are usually
about 1.5 KB and fit one message.

| `error` | Meaning |
|---|---|
| `no_offer` | this bot has no such offer from you: another bot serves the group, the ids are wrong, or it was forgotten (a minute after the answer was ready, or a minute after the last piece of an offer that never completed) |
| `no_agent` | the topic has no live agent session of yours in that group |
| `no_voice` | the topic's agent can't take calls (not Codex) |
| `bad_offer` | a malformed piece, pieces that disagree, or not an SDP offer of at most 64 KB once unpacked |
| `busy` | another call is starting; the bot starts one at a time |
| `timeout` | no answer from Codex within 30 s |
| `failed` | Codex refused or its protocol changed (the bot's log says which) |

## 3. The call

Set the answer as the remote description. The call ends when the phone closes
its peer connection; the bot does nothing on hang-up. It also ends if the
Codex daemon restarts (Codex updates itself).

The voice has the whole power of that Codex session, with the same sandbox
and permissions as typing into the topic.

What the voice model knows: Codex gives it the session's recent turns and a
map of the machine. The bot adds a note on whose voice it is: the agent's
name, the machine (`KIKUBOT_HOST_NAME`) and the folder. Without the note,
asked where it runs, the model answered by itself as a generic cloud
assistant, and the call felt like a fresh session.

## Notes for maintainers

The realtime methods are experimental in Codex's protocol. When calls break
after a Codex update, the bot log names the Codex build and the realtime
events it saw; compare `codex app-server generate-json-schema --experimental`
for `thread/realtime/*`. Code: `codex_voice.py`, `handlers/voice_call.py`.
Verified on Codex 0.179.0.
