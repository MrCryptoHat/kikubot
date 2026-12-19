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

Everything goes through Telegram, so no public address is needed: a bot at
home behind a router serves calls too. Requires inline mode
([agent-status-format.md](agent-status-format.md#turning-it-on)).

## 1. Offer: a document in the topic

Send a **document named `voice-offer.sdp`** to the topic:

- the raw SDP offer in UTF-8, starting with `v=0`, at most 64 KB;
- a mic track and a data channel `oai-events` (the voice model's events:
  `session.started`, `output_transcript.added`, `turn.*`…);
- no need to wait for ICE gathering: OpenAI's side is ICE-lite with public
  addresses.

Only a user in `ALLOWED_USERS` can start a call. The bot never passes this
file to the agent and posts nothing in reply. Delete the offer message once
you have the answer.

## 2. Answer: inline query

```
voice <chat_id>:<thread_id> <message_id>
```

`message_id` is the offer message's id; in a supergroup it is the same in the
client and in the Bot API. Ask right after sending, then every 0.5 s until the
state is final. Answers are `is_personal`, `cache_time=0`, and only the user
who sent the offer gets them. A query waits up to 1.5 s, first for the offer
message itself (your first query may reach the bot before it), then for the
start in flight, before answering `pending` or `no_offer`.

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
| `no_offer` | this bot has no such offer from you: another bot serves the group, the ids are wrong, or the answer was forgotten (a minute after it was ready) |
| `no_agent` | the topic has no live agent session |
| `no_voice` | the topic's agent can't take calls (not Codex) |
| `bad_offer` | not an SDP offer, or over 64 KB |
| `busy` | another call is starting; the bot starts one at a time |
| `timeout` | no answer from Codex within 30 s |
| `failed` | Codex refused or its protocol changed (the bot's log says which) |

## 3. The call

Set the answer as the remote description. The call ends when the phone closes
its peer connection; the bot does nothing on hang-up. It also ends if the
Codex daemon restarts (Codex updates itself).

The voice has the whole power of that Codex session, with the same sandbox
and permissions as typing into the topic.

## Notes for maintainers

The realtime methods are experimental in Codex's protocol. When calls break
after a Codex update, the bot log names the Codex build and the realtime
events it saw; compare `codex app-server generate-json-schema --experimental`
for `thread/realtime/*`. Code: `codex_voice.py`, `handlers/voice_call.py`.
Verified on Codex 0.179.0.
