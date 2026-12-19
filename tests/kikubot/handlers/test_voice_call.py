"""Tests for voice calls: the offer document in a topic, the answer inline."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kikubot import codex_voice
from kikubot.handlers import voice_call
from kikubot.runtimes import get_runtime

CHAT = -1001234567890
OWNER = 111
OFFER = b"v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\n"
ANSWER = "v=0\r\no=answer\r\n"
THREAD_ID = "0190a3c1-1111-7222-8333-444455556666"


class _FakeSM:
    def __init__(self) -> None:
        self.bindings = {OWNER: {42: "@5", 43: "@6"}}
        self.runtimes = {"@5": "codex", "@6": "claude"}
        self.window_states = {
            "@5": SimpleNamespace(cwd="/w/agent", session_id=THREAD_ID),
            "@6": SimpleNamespace(cwd="/w/other", session_id="x"),
        }
        self.calls: list[tuple] = []

    def get_window_for_thread(self, uid, thread):
        return self.bindings.get(uid, {}).get(thread)

    def window_runtime(self, binding):
        return self.runtimes[binding]

    @staticmethod
    def _is_docker_binding(value):
        return value.startswith("docker:")


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    sm = _FakeSM()
    monkeypatch.setattr(voice_call, "session_manager", sm)
    monkeypatch.setattr(voice_call, "is_user_allowed", lambda uid: uid == OWNER)
    monkeypatch.setattr(voice_call.config, "canonical_user_id", lambda uid: uid)
    monkeypatch.setattr(
        voice_call, "effective_user", lambda u: SimpleNamespace(id=u.uid)
    )
    monkeypatch.setattr(voice_call, "get_thread_id", lambda u: u.thread)
    monkeypatch.setattr(get_runtime("codex"), "cli_binary", lambda: "/bin/codex")
    monkeypatch.setattr(voice_call, "_offers", {})

    async def fake_start(binary, cwd, offer, thread_id=None):
        sm.calls.append((binary, cwd, offer, thread_id))
        return ANSWER

    monkeypatch.setattr(codex_voice, "start_call", fake_start)
    return sm


def _offer_update(thread: int, msg_id: int = 900, uid: int = OWNER, body=OFFER):
    file = SimpleNamespace(
        download_as_bytearray=AsyncMock(return_value=bytearray(body))
    )
    doc = SimpleNamespace(
        file_name="voice-offer.sdp",
        file_size=len(body),
        get_file=AsyncMock(return_value=file),
    )
    message = SimpleNamespace(document=doc, chat_id=CHAT, message_id=msg_id)
    return SimpleNamespace(
        message=message,
        effective_user=SimpleNamespace(id=uid),
        uid=uid,
        thread=thread,
    )


async def _ask(uid: int, thread: int, msg_id: int = 900) -> list[tuple[str, str]]:
    query = SimpleNamespace(answer=AsyncMock())
    await voice_call.answer_voice_query(query, uid, CHAT, thread, msg_id)
    results = query.answer.call_args.args[0]
    kw = query.answer.call_args.kwargs
    assert kw == {"cache_time": 0, "is_personal": True}
    return [(r.id, r.input_message_content.message_text) for r in results]


def _first(answer: list[tuple[str, str]]) -> dict:
    assert answer[0][0] == "voice.v1.json"
    return json.loads(answer[0][1])


def test_offer_filter_takes_only_the_offer_file() -> None:
    def msg(name):
        return SimpleNamespace(document=SimpleNamespace(file_name=name))

    assert voice_call.VOICE_OFFER.filter(msg("voice-offer.sdp"))
    assert not voice_call.VOICE_OFFER.filter(msg("notes.sdp"))
    assert not voice_call.VOICE_OFFER.filter(SimpleNamespace(document=None))


def test_parse_voice_target() -> None:
    assert voice_call.parse_voice_target(f"voice {CHAT}:42 900") == (CHAT, 42, 900)
    assert voice_call.parse_voice_target(f"voice {CHAT}:42") is None
    assert voice_call.parse_voice_target("voices 1:2 3") is None


async def test_codex_topic_gets_the_answer_sdp(env) -> None:
    await voice_call.voice_offer_handler(_offer_update(42), None)
    assert env.calls == [("/bin/codex", "/w/agent", OFFER.decode(), THREAD_ID)]
    assert _first(await _ask(OWNER, 42)) == {"v": 1, "ok": True, "sdp": ANSWER}


async def test_pending_while_codex_thinks_then_the_answer(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(voice_call, "INLINE_HOLD_SEC", 0.01)
    release = asyncio.Event()

    async def slow_start(*_a, **_kw):
        await release.wait()
        return ANSWER

    monkeypatch.setattr(codex_voice, "start_call", slow_start)
    task = asyncio.create_task(voice_call.voice_offer_handler(_offer_update(42), None))
    await asyncio.sleep(0)
    assert _first(await _ask(OWNER, 42)) == {"v": 1, "state": "pending"}
    release.set()
    await task
    assert _first(await _ask(OWNER, 42))["ok"] is True


async def test_a_query_waits_briefly_for_a_start_in_flight(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def quick_start(*_a, **_kw):
        await asyncio.sleep(0.05)
        return ANSWER

    monkeypatch.setattr(codex_voice, "start_call", quick_start)
    task = asyncio.create_task(voice_call.voice_offer_handler(_offer_update(42), None))
    await asyncio.sleep(0)
    assert _first(await _ask(OWNER, 42))["sdp"] == ANSWER
    await task


async def test_claude_topic_has_no_voice(env) -> None:
    await voice_call.voice_offer_handler(_offer_update(43), None)
    assert env.calls == []
    assert _first(await _ask(OWNER, 43)) == {"v": 1, "ok": False, "error": "no_voice"}


async def test_topic_without_agent(env) -> None:
    await voice_call.voice_offer_handler(_offer_update(44), None)
    assert _first(await _ask(OWNER, 44))["error"] == "no_agent"


async def test_not_an_sdp_offer(env) -> None:
    await voice_call.voice_offer_handler(_offer_update(42, body=b"hello"), None)
    assert env.calls == []
    assert _first(await _ask(OWNER, 42))["error"] == "bad_offer"


async def test_codex_refusal_reaches_the_client(env, monkeypatch) -> None:
    async def busy(*_a, **_kw):
        raise codex_voice.VoiceError("busy")

    monkeypatch.setattr(codex_voice, "start_call", busy)
    await voice_call.voice_offer_handler(_offer_update(42), None)
    assert _first(await _ask(OWNER, 42))["error"] == "busy"


async def test_unknown_or_foreign_offer(env, monkeypatch) -> None:
    monkeypatch.setattr(voice_call, "INLINE_HOLD_SEC", 0.05)
    assert _first(await _ask(OWNER, 42, msg_id=1))["error"] == "no_offer"
    await voice_call.voice_offer_handler(_offer_update(42), None)
    assert _first(await _ask(222, 42))["error"] == "no_offer"  # not the sender
    assert _first(await _ask(OWNER, 43))["error"] == "no_offer"  # wrong topic


async def test_strangers_offer_starts_nothing(env) -> None:
    await voice_call.voice_offer_handler(_offer_update(42, uid=222), None)
    assert env.calls == [] and voice_call._offers == {}


async def test_answer_is_forgotten_after_a_minute(env, monkeypatch) -> None:
    await voice_call.voice_offer_handler(_offer_update(42), None)
    monkeypatch.setattr(voice_call, "ANSWER_KEEP_SEC", -1)
    monkeypatch.setattr(voice_call, "INLINE_HOLD_SEC", 0.05)
    assert _first(await _ask(OWNER, 42))["error"] == "no_offer"


def test_long_sdp_goes_in_parts() -> None:
    sdp = "v=0\r\n" + "a=candidate:" + "x" * 9000 + "\r\n"
    msgs = voice_call.voice_messages({"v": 1, "ok": True, "sdp": sdp})
    meta = json.loads(msgs[0][1])
    assert meta == {"v": 1, "ok": True, "parts": len(msgs) - 1}
    assert [rid for rid, _ in msgs[1:]] == [f"voice.{i}" for i in range(1, len(msgs))]
    assert all(len(text) <= 4096 for _, text in msgs)
    assert "".join(json.loads(text)["d"] for _, text in msgs[1:]) == sdp


def test_short_sdp_is_one_message() -> None:
    msgs = voice_call.voice_messages({"v": 1, "ok": True, "sdp": ANSWER})
    assert len(msgs) == 1 and json.loads(msgs[0][1])["sdp"] == ANSWER


async def test_a_query_ahead_of_its_offer_waits_for_it(env) -> None:
    # The client knows the offer's id as soon as Telegram accepts it; its
    # first query can reach the bot before the offer message does.
    query = asyncio.create_task(_ask(OWNER, 42))
    await asyncio.sleep(0.1)
    await voice_call.voice_offer_handler(_offer_update(42), None)
    assert _first(await query) == {"v": 1, "ok": True, "sdp": ANSWER}
