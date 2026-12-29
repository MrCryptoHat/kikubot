"""Tests for voice calls: the phone's offer in inline pieces, the answer inline."""

from __future__ import annotations

import asyncio
import base64
import json
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kikubot import codex_voice
from kikubot.handlers import voice_call
from kikubot.runtimes import get_runtime

CHAT = -1001234567890
OWNER = 111
OFFER = "v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\n"
ANSWER = "v=0\r\no=answer\r\n"
THREAD_ID = "0190a3c1-1111-7222-8333-444455556666"
OID = "k3j9x0abcd"


class _FakeSM:
    def __init__(self) -> None:
        self.bindings = {OWNER: {42: "@5", 43: "@6", 45: "@7"}}
        self.chats = {42: CHAT, 43: CHAT, 45: CHAT}
        self.runtimes = {"@5": "codex", "@6": "claude", "@7": "grok"}
        self.window_states = {
            "@5": SimpleNamespace(cwd="/w/agent", session_id=THREAD_ID),
            "@6": SimpleNamespace(cwd="/w/other", session_id="x"),
        }
        self.calls: list[tuple] = []

    def get_window_for_thread(self, uid, thread):
        return self.bindings.get(uid, {}).get(thread)

    def resolve_chat_id(self, _uid, thread):
        return self.chats.get(thread)

    def window_runtime(self, binding):
        return self.runtimes[binding]

    def get_display_name(self, binding):
        return {"@5": "helper"}.get(binding, binding)

    @staticmethod
    def _is_docker_binding(value):
        return value.startswith("docker:")

    workspace = None  # a container agent's workspace on the host, in tests

    def resolve_agent_file_path(self, binding, raw):
        from pathlib import Path

        if binding.startswith("docker:"):
            rel = raw.removeprefix("/workspace/")
            return self.workspace / rel if self.workspace else None
        return Path(raw)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    sm = _FakeSM()
    monkeypatch.setattr(voice_call, "session_manager", sm)
    monkeypatch.setattr(voice_call.config, "host_name", "box")
    monkeypatch.setattr(voice_call.config, "voice_call_language", "")
    monkeypatch.setattr(get_runtime("codex"), "cli_binary", lambda: "/bin/codex")
    monkeypatch.setattr(voice_call, "_offers", {})

    async def fake_start(binary, cwd, offer, thread_id=None, note=None, **kw):
        sm.calls.append((binary, cwd, offer, thread_id, note))
        sm.start_instructions = kw.get("start_instructions")
        return ANSWER

    monkeypatch.setattr(codex_voice, "start_call", fake_start)
    return sm


def _pack(sdp: str | bytes = OFFER, size: int = 8) -> list[str]:
    """The phone's encoding: raw deflate, base64url without `=`, sliced."""
    raw = sdp.encode() if isinstance(sdp, str) else sdp
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    text = base64.urlsafe_b64encode(c.compress(raw) + c.flush()).decode().rstrip("=")
    return [text[i : i + size] for i in range(0, len(text), size)]


def _results(query) -> list[tuple[str, str]]:
    results = query.answer.call_args.args[0]
    assert query.answer.call_args.kwargs == {"cache_time": 0, "is_personal": True}
    return [(r.id, r.input_message_content.message_text) for r in results]


def _first(answer: list[tuple[str, str]]) -> dict:
    assert answer[0][0] == "voice.v1.json"
    return json.loads(answer[0][1])


async def _piece(
    i: int, n: int, data: str, *, uid=OWNER, thread=42, oid=OID, bot=None
) -> dict:
    query = SimpleNamespace(answer=AsyncMock())
    await voice_call.answer_voice_piece(
        query, uid, CHAT, thread, oid, i, n, data, bot=bot
    )
    return _first(_results(query))


async def _send(pieces: list[str], **kw) -> list[dict]:
    n = len(pieces)
    return [await _piece(i, n, p, **kw) for i, p in enumerate(pieces, 1)]


async def _settle() -> None:
    tasks = [o.task for o in voice_call._offers.values() if o.task is not None]
    await asyncio.gather(*tasks)


async def _ask(uid=OWNER, thread=42, oid=OID) -> list[tuple[str, str]]:
    query = SimpleNamespace(answer=AsyncMock())
    await voice_call.answer_voice_query(query, uid, CHAT, thread, oid)
    return _results(query)


def test_parse_piece_and_poll() -> None:
    q = f"voice {CHAT}:42 up {OID} 2/5 abc-_9"
    assert voice_call.parse_voice_piece(q) == (CHAT, 42, OID, 2, 5, "abc-_9")
    assert voice_call.parse_voice_target(q) is None
    assert voice_call.parse_voice_target(f"voice {CHAT}:42 {OID}") == (CHAT, 42, OID)
    assert voice_call.parse_voice_piece(f"voice {CHAT}:42 {OID}") is None
    assert voice_call.parse_voice_target(f"voice {CHAT}:42") is None


async def test_offer_in_pieces_gets_the_answer(env) -> None:
    pieces = _pack()
    assert len(pieces) > 3
    states = await _send(pieces)
    assert all(s == {"v": 1, "state": "pending"} for s in states)
    await _settle()
    [(binary, cwd, offer, thread_id, note)] = env.calls
    assert (binary, cwd, offer, thread_id) == (
        "/bin/codex",
        "/w/agent",
        OFFER,
        THREAD_ID,
    )
    assert "«helper»" in note and "«box»" in note and "/w/agent" in note
    assert voice_call.HANG_UP_NOTE in note  # the phone hangs up on «отбой»
    # A Codex session hears it is on a call from the call's start instructions.
    assert env.start_instructions == voice_call.voice_relay.CALL_HINT
    assert _first(await _ask()) == {"v": 1, "ok": True, "sdp": ANSWER}


async def test_pieces_in_any_order_and_repeated(env) -> None:
    pieces = _pack()
    n = len(pieces)
    order = [n, 1, 1, *range(2, n)]  # the last first, a resend of the first
    for i in order:
        await _piece(i, n, pieces[i - 1])
    await _settle()
    assert len(env.calls) == 1 and env.calls[0][2] == OFFER


async def test_a_resent_piece_after_the_answer_returns_it(env) -> None:
    pieces = _pack()
    await _send(pieces)
    await _settle()
    assert await _piece(1, len(pieces), pieces[0]) == {
        "v": 1,
        "ok": True,
        "sdp": ANSWER,
    }
    assert len(env.calls) == 1  # no second start


@pytest.mark.parametrize(
    "oid,i,n,data",
    [
        ("short", 1, 2, "abcd"),  # id is not 10 [a-z0-9]
        ("K3J9X0ABCD", 1, 2, "abcd"),
        (OID, 3, 2, "abcd"),  # i past n
        (OID, 0, 2, "abcd"),
        (OID, 1, 25, "abcd"),  # n over 24
        (OID, 1, 2, "a" * 201),  # piece too long
        (OID, 1, 2, "ab+/"),  # not base64url
    ],
)
async def test_a_malformed_piece_is_bad_offer_and_records_nothing(
    env, oid, i, n, data
) -> None:
    assert (await _piece(i, n, data, oid=oid))["error"] == "bad_offer"
    assert voice_call._offers == {}


async def test_pieces_that_disagree_fail_the_offer(env) -> None:
    pieces = _pack()
    n = len(pieces)
    await _piece(1, n, pieces[0])
    assert (await _piece(1, n, pieces[1]))["error"] == "bad_offer"
    assert (await _piece(2, n, pieces[1]))["error"] == "bad_offer"  # stays failed
    assert _first(await _ask())["error"] == "bad_offer"
    assert env.calls == []


async def test_another_count_for_the_same_offer_fails_it(env) -> None:
    pieces = _pack()
    await _piece(1, len(pieces), pieces[0])
    assert (await _piece(2, len(pieces) + 1, pieces[1]))["error"] == "bad_offer"


async def test_not_an_sdp_offer(env) -> None:
    states = await _send(_pack("hello there"))
    assert states[-1]["error"] == "bad_offer"
    assert env.calls == []


async def test_an_inflate_bomb_is_bad_offer(env) -> None:
    bomb = b"v=0\r\n" + b"a" * (codex_voice.MAX_OFFER_BYTES + 10)
    pieces = _pack(bomb, size=200)
    assert len(pieces) <= voice_call.MAX_PIECES
    assert (await _send(pieces))[-1]["error"] == "bad_offer"
    assert env.calls == []


async def test_claude_topic_talks_through_a_relay(env, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(voice_call.config, "config_dir", tmp_path)
    monkeypatch.setattr(voice_call.config, "voice_relay_model", "small")
    relayed: list[dict] = []

    async def fake_relay(binary, offer, **kw):
        relayed.append({"binary": binary, "offer": offer, **kw})
        return ANSWER

    monkeypatch.setattr(codex_voice, "start_relay_call", fake_relay)
    ask = AsyncMock(return_value="all green")
    monkeypatch.setattr(voice_call.voice_relay, "ask", ask)
    monkeypatch.setattr(
        voice_call.voice_relay, "recent_history", AsyncMock(return_value="User: hi")
    )
    bot = object()
    await _send(_pack(), thread=43, bot=bot)
    await _settle()
    assert env.calls == []  # not the Codex path
    # The bot holds a relay call: a poll says it is up.
    live = {"v": 1, "ok": True, "sdp": ANSWER, "call": "live"}
    assert _first(await _ask(thread=43)) == live
    [r] = relayed
    assert (r["binary"], r["offer"], r["model"]) == ("/bin/codex", OFFER, "small")
    assert (
        r["cwd"] == str(tmp_path / "voice-relay")
        and (tmp_path / "voice-relay").is_dir()
    )
    assert (
        "«@6»" in r["instructions"] and "«box»" in r["note"] and "/w/other" in r["note"]
    )
    assert voice_call.HANG_UP_NOTE in r["note"]
    assert r["memory"].endswith("User: hi")
    push = AsyncMock()
    r["on_up"](push)  # the call is up: the agent's texts go to its voice
    assert voice_call.voice_relay._watchers["@6"] is push
    r["on_down"](push)
    assert "@6" not in voice_call.voice_relay._watchers
    # The relay is gone (a restart, the cap): the phone's poll learns it.
    assert _first(await _ask(thread=43)) == {"v": 1, "ok": True, "call": "ended"}
    # The relay's requests reach this topic's own agent.
    assert await r["ask"]("status?") == "all green"
    assert await r["ask"]("and now?") == "all green"
    # Only the call's first request tells the agent it is on a call.
    assert ask.await_args_list[0].args == (bot, OWNER, 43, "@6", "status?")
    assert ask.await_args_list[0].kwargs == {"first": True}
    assert ask.await_args_list[1].kwargs == {"first": False}


async def test_a_relay_needs_codex_installed(env, monkeypatch) -> None:
    monkeypatch.setattr(get_runtime("codex"), "cli_binary", lambda: None)
    await _send(_pack(), thread=43, bot=object())
    await _settle()
    assert _first(await _ask(thread=43)) == {"v": 1, "ok": False, "error": "no_voice"}


async def test_a_runtime_without_voice(env) -> None:
    await _send(_pack(), thread=45, bot=object())
    await _settle()
    assert env.calls == []
    assert _first(await _ask(thread=45)) == {"v": 1, "ok": False, "error": "no_voice"}


async def test_topic_without_agent(env) -> None:
    await _send(_pack(), thread=44)
    await _settle()
    assert _first(await _ask(thread=44))["error"] == "no_agent"


async def test_topic_of_another_group_is_no_agent(env) -> None:
    env.chats[42] = -1009999999999
    await _send(_pack())
    await _settle()
    assert env.calls == []
    assert _first(await _ask())["error"] == "no_agent"


async def test_codex_refusal_reaches_the_client(env, monkeypatch) -> None:
    async def busy(*_a, **_kw):
        raise codex_voice.VoiceError("busy")

    monkeypatch.setattr(codex_voice, "start_call", busy)
    await _send(_pack())
    await _settle()
    assert _first(await _ask())["error"] == "busy"


async def test_a_crash_in_the_start_is_failed(env, monkeypatch) -> None:
    async def broken(*_a, **_kw):
        raise KeyError("sdp")

    monkeypatch.setattr(codex_voice, "start_call", broken)
    await _send(_pack())
    await _settle()
    assert _first(await _ask())["error"] == "failed"


async def test_pending_while_codex_thinks_then_the_answer(env, monkeypatch) -> None:
    monkeypatch.setattr(voice_call, "INLINE_HOLD_SEC", 0.01)
    release = asyncio.Event()

    async def slow_start(*_a, **_kw):
        await release.wait()
        return ANSWER

    monkeypatch.setattr(codex_voice, "start_call", slow_start)
    await _send(_pack())
    assert _first(await _ask()) == {"v": 1, "state": "pending"}
    release.set()
    await _settle()
    assert _first(await _ask())["ok"] is True


async def test_a_poll_waits_briefly_for_a_start_in_flight(env, monkeypatch) -> None:
    async def quick_start(*_a, **_kw):
        await asyncio.sleep(0.05)
        return ANSWER

    monkeypatch.setattr(codex_voice, "start_call", quick_start)
    await _send(_pack())
    assert _first(await _ask())["sdp"] == ANSWER


async def test_a_poll_ahead_of_the_pieces_waits_for_them(env) -> None:
    poll = asyncio.create_task(_ask())
    await asyncio.sleep(0.1)
    await _send(_pack())
    assert _first(await poll) == {"v": 1, "ok": True, "sdp": ANSWER}


async def test_unknown_or_foreign_offer(env, monkeypatch) -> None:
    monkeypatch.setattr(voice_call, "INLINE_HOLD_SEC", 0.05)
    assert _first(await _ask(oid="zzzzzzzzzz"))["error"] == "no_offer"
    pieces = _pack()
    await _send(pieces)
    await _settle()
    assert _first(await _ask(uid=222))["error"] == "no_offer"  # not the sender
    assert _first(await _ask(thread=43))["error"] == "no_offer"  # wrong topic
    # Someone else's piece under the same id neither joins nor spoils it.
    assert (await _piece(1, len(pieces), pieces[0], uid=222))["error"] == "no_offer"
    assert _first(await _ask())["ok"] is True


async def test_answer_is_forgotten_after_a_minute(env, monkeypatch) -> None:
    await _send(_pack())
    await _settle()
    monkeypatch.setattr(voice_call, "ANSWER_KEEP_SEC", -1)
    monkeypatch.setattr(voice_call, "INLINE_HOLD_SEC", 0.05)
    assert _first(await _ask())["error"] == "no_offer"


async def test_an_offer_missing_pieces_is_forgotten_after_a_minute(
    env, monkeypatch
) -> None:
    pieces = _pack()
    await _piece(1, len(pieces), pieces[0])
    monkeypatch.setattr(voice_call, "ANSWER_KEEP_SEC", -1)
    monkeypatch.setattr(voice_call, "INLINE_HOLD_SEC", 0.05)
    assert _first(await _ask())["error"] == "no_offer"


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


async def test_the_callers_style_rides_with_the_offer(env) -> None:
    body = json.dumps({"sdp": OFFER, "style": "Коротко, на «ты», без воды."})
    await _send(_pack(body))
    await _settle()
    [(_, _, offer, _, note)] = env.calls
    assert offer == OFFER
    assert note.endswith("Коротко, на «ты», без воды.")


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"sdp": OFFER, "style": "x" * 2001}),  # not a style any more
        json.dumps({"style": "short"}),  # no offer
        json.dumps(["v=0"]),
        json.dumps({"sdp": "hello", "style": ""}),
    ],
)
async def test_a_bad_offer_with_a_style_is_bad_offer(env, body) -> None:
    states = await _send(_pack(body, size=200))
    assert states[-1]["error"] == "bad_offer"
    assert env.calls == []


def test_the_voice_ignores_other_languages_only_when_told_the_users(
    env, monkeypatch
) -> None:
    assert "any other language" not in voice_call._with_style("NOTE", "", "")
    assert "another language" not in voice_call.voice_relay.relay_instructions("a")
    monkeypatch.setattr(voice_call.config, "voice_call_language", "Welsh")
    # A request comes with the bystanders' talk before it: whoever takes it
    # (the relay, a Codex session) is told to drop that part.
    assert "The user speaks Welsh." in voice_call.voice_relay.relay_instructions("a")
    note = voice_call._with_style("NOTE", "FOLDER", "")
    assert "The user speaks Welsh to you" in note and "{" not in note
    # The bot's own rule, before the folder's file ("manner only").
    assert note.index("any other language") < note.index("FOLDER")


async def test_the_agents_folder_has_its_own_voice_instructions(env, tmp_path) -> None:
    env.window_states["@5"].cwd = str(tmp_path)
    (tmp_path / ".kikubot").mkdir()
    (tmp_path / ".kikubot" / "voice.md").write_text("Не читай вслух номера заказов.\n")
    body = json.dumps({"sdp": OFFER, "style": "Коротко."})
    await _send(_pack(body))
    await _settle()
    [(_, _, _, _, note)] = env.calls
    # The bot's note, then the folder's instructions, then the caller's style.
    assert note.index("Не читай вслух номера заказов.") < note.index("Коротко.")


def test_folder_voice_instructions_absent_long_or_in_a_container(env, tmp_path) -> None:
    assert voice_call._folder_voice("@5", str(tmp_path)) == ""  # no file
    (tmp_path / ".kikubot").mkdir()
    (tmp_path / ".kikubot" / "voice.md").write_text("x" * 3000)
    assert len(voice_call._folder_voice("@5", str(tmp_path))) == 2000
    env.workspace = tmp_path  # a container agent: its workspace on the host
    assert voice_call._folder_voice("docker:box", None) == "x" * 2000
    env.workspace = None
    assert voice_call._folder_voice("docker:box", None) == ""


def test_a_fifo_for_a_voice_file_doesnt_hang_the_bot(env, tmp_path) -> None:
    import os

    (tmp_path / ".kikubot").mkdir()
    os.mkfifo(tmp_path / ".kikubot" / "voice.md")  # a container could plant one
    assert voice_call._folder_voice("@5", str(tmp_path)) == ""
    os.remove(tmp_path / ".kikubot" / "voice.md")
    (tmp_path / "elsewhere.md").write_text("secret")
    os.symlink(tmp_path / "elsewhere.md", tmp_path / ".kikubot" / "voice.md")
    assert voice_call._folder_voice("@5", str(tmp_path)) == ""  # not through a link


async def _one_sweep(monkeypatch, tmp_path, sweep) -> None:
    """Run the janitor until it has slept once after its first look."""
    monkeypatch.setattr(voice_call.config, "config_dir", tmp_path)
    monkeypatch.setattr(voice_call, "RELAY_SWEEP_FIRST_SEC", 0)
    monkeypatch.setattr(voice_call, "RELAY_SWEEP_SEC", 3600)
    monkeypatch.setattr(codex_voice, "sweep_relays", sweep)
    task = asyncio.create_task(voice_call.relay_janitor())
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()  # a failed sweep doesn't end the loop
    task.cancel()


async def test_the_janitor_sweeps_the_relay_folder(env, monkeypatch, tmp_path) -> None:
    (tmp_path / "voice-relay").mkdir()
    sweep = AsyncMock(return_value=2)
    await _one_sweep(monkeypatch, tmp_path, sweep)
    sweep.assert_awaited_once_with("/bin/codex", str(tmp_path / "voice-relay"))


async def test_no_relay_ever_ran_no_codex_started(env, monkeypatch, tmp_path) -> None:
    sweep = AsyncMock(return_value=0)
    await _one_sweep(monkeypatch, tmp_path, sweep)
    sweep.assert_not_awaited()


async def test_a_failed_sweep_is_tried_again_later(env, monkeypatch, tmp_path) -> None:
    (tmp_path / "voice-relay").mkdir()
    sweep = AsyncMock(side_effect=codex_voice.VoiceError("failed", "gone"))
    await _one_sweep(monkeypatch, tmp_path, sweep)
    sweep.assert_awaited_once()


async def test_a_held_call_outlives_the_answer_minute(
    env, monkeypatch, tmp_path
) -> None:
    """The phone polls a relay call's state for as long as it lasts; once the
    bot no longer holds it, for a minute more, then the offer is forgotten
    (as after a bot restart, which the phone takes for the same)."""
    monkeypatch.setattr(voice_call.config, "config_dir", tmp_path)
    downs: list = []

    async def fake_relay(binary, offer, **kw):
        downs.append(kw["on_down"])
        return ANSWER

    monkeypatch.setattr(codex_voice, "start_relay_call", fake_relay)
    monkeypatch.setattr(
        voice_call.voice_relay, "recent_history", AsyncMock(return_value="")
    )
    await _send(_pack(), thread=43, bot=object())
    await _settle()
    monkeypatch.setattr(voice_call, "ANSWER_KEEP_SEC", -1)
    monkeypatch.setattr(voice_call, "INLINE_HOLD_SEC", 0.05)
    assert _first(await _ask(thread=43))["call"] == "live"  # past the minute
    downs[0](AsyncMock())
    assert _first(await _ask(thread=43))["error"] == "no_offer"


async def test_a_codex_topic_call_has_no_call_state(env) -> None:
    """The bot doesn't hold a Codex topic's call: no state to promise."""
    await _send(_pack())
    await _settle()
    assert "call" not in _first(await _ask())
