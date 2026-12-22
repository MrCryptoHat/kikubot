"""Tests for codex_voice — the app-server conversation behind a voice call."""

import asyncio
import json
import time
from typing import Any

import pytest
from unittest.mock import AsyncMock

from kikubot import codex_voice
from kikubot.codex_voice import VoiceError, _pick_thread, start_call

THREAD = "0190a3c1-1111-7222-8333-444455556666"
OFFER = "v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\n"
ANSWER = "v=0\r\no=answer\r\n"


class TestPickThread:
    def test_own_thread_wins_over_a_newer_one_in_the_folder(self) -> None:
        threads = [
            {"id": "other", "cwd": "/w/a", "updatedAt": 9},
            {"id": THREAD, "cwd": "/w/a", "updatedAt": 1},
        ]
        assert _pick_thread(threads, "/w/a", THREAD)["id"] == THREAD

    def test_falls_back_to_the_newest_in_the_folder(self) -> None:
        threads = [
            {"id": "old", "cwd": "/w/a", "updatedAt": 1},
            {"id": "new", "cwd": "/w/a", "updatedAt": 5},
            {"id": "elsewhere", "cwd": "/w/b", "updatedAt": 9},
        ]
        assert _pick_thread(threads, "/w/a", "gone")["id"] == "new"

    def test_folder_through_a_symlink_is_the_same_folder(self, tmp_path) -> None:
        real = tmp_path / "drive" / "agent"
        real.mkdir(parents=True)
        link = tmp_path / "agent"
        link.symlink_to(real)
        threads = [{"id": THREAD, "cwd": str(real)}]
        assert _pick_thread(threads, str(link), None)["id"] == THREAD

    @pytest.mark.parametrize(
        "extra",
        [{"ephemeral": True}, {"parentThreadId": "p"}, {"attachedToThreadId": "p"}],
    )
    def test_never_a_side_sub_or_ephemeral_thread(self, extra: dict) -> None:
        threads = [{"id": THREAD, "cwd": "/w/a", **extra}]
        assert _pick_thread(threads, "/w/a", THREAD) is None

    def test_nothing_live_in_the_folder(self) -> None:
        assert _pick_thread([{"id": "x", "cwd": "/w/b"}], "/w/a", None) is None


class _FakeDaemon:
    """The app-server as the proxy shows it: replies plus notifications."""

    def __init__(self, after_start: list[dict[str, Any]], threads=None) -> None:
        self.after_start = after_start
        self.threads = (
            threads if threads is not None else [{"id": THREAD, "cwd": "/w/a"}]
        )
        self.sent: list[dict[str, Any]] = []
        self.start_id = "relay-thread"
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.closed = False
        # thread/list pages by the `archived` filter; thread/delete drops ids
        self.listing: dict[bool, list[list[dict[str, Any]]]] = {}
        self.deleted: list[str] = []

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.sent.append(msg)
        method, mid = msg.get("method"), msg.get("id")
        if mid is None or method is None:
            return  # a notification (initialized) or our reply to a request
        result: dict[str, Any] = {}
        if method == "initialize":
            result = {"userAgent": "codex-test/0"}
        elif method == "thread/loaded/list":
            result = {"data": [t["id"] for t in self.threads]}
        elif method == "thread/start":
            result = {"thread": {"id": self.start_id}}
        elif method == "thread/read":
            tid = msg["params"]["threadId"]
            result = {"thread": next(t for t in self.threads if t["id"] == tid)}
        elif method == "thread/list":
            pages = self.listing.get(bool(msg["params"].get("archived")), [[]])
            i = int(msg["params"].get("cursor") or 0)
            more = i + 1 < len(pages)
            result = {"data": pages[i], "nextCursor": str(i + 1) if more else None}
        elif method == "thread/delete":
            self.deleted.append(msg["params"]["threadId"])
        elif method == "thread/realtime/start":
            # A notification racing ahead of the reply must not be lost.
            for note in self.after_start:
                await self.inbox.put(json.dumps(note))
        await self.inbox.put(json.dumps({"id": mid, "result": result}))

    async def recv(self) -> str:
        return await self.inbox.get()

    async def close(self) -> None:
        self.closed = True

    def methods(self) -> list[str]:
        return [m.get("method", "") for m in self.sent]


class _FakeProc:
    returncode = None
    stderr = None

    def terminate(self) -> None:
        self.returncode = 0

    async def wait(self) -> int:
        return 0


@pytest.fixture
def daemon(monkeypatch: pytest.MonkeyPatch):
    holder: dict[str, _FakeDaemon] = {}

    def install(after_start: list[dict[str, Any]], threads=None) -> _FakeDaemon:
        holder["d"] = _FakeDaemon(after_start, threads)
        return holder["d"]

    async def fake_exec(*_a, **_kw):
        return _FakeProc()

    async def fake_connect(*_a, **_kw):
        return holder["d"]

    monkeypatch.setattr(codex_voice.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(codex_voice.websockets, "connect", fake_connect)
    return install


def _note(method: str, **params: Any) -> dict[str, Any]:
    return {"method": method, "params": {"threadId": THREAD, **params}}


async def test_answer_comes_back_from_the_sdp_notification(daemon) -> None:
    d = daemon([_note("thread/realtime/sdp", sdp=ANSWER)])
    assert await start_call("codex", "/w/a", OFFER, THREAD) == ANSWER
    start = next(m for m in d.sent if m.get("method") == "thread/realtime/start")
    assert start["params"]["threadId"] == THREAD
    assert start["params"]["transport"] == {"type": "webrtc", "sdp": OFFER}
    assert start["params"]["version"] == "v3"
    assert "initialItems" not in start["params"]
    init = next(m for m in d.sent if m.get("method") == "initialize")
    assert init["params"]["capabilities"] == {"experimentalApi": True}
    assert "thread/realtime/stop" not in d.methods()  # the call stays up
    assert d.closed


async def test_another_threads_answer_is_not_ours(daemon) -> None:
    other = {
        "method": "thread/realtime/sdp",
        "params": {"threadId": "x", "sdp": "v=0 no"},
    }
    daemon([other, _note("thread/realtime/sdp", sdp=ANSWER)])
    assert await start_call("codex", "/w/a", OFFER, THREAD) == ANSWER


async def test_start_instructions_reach_the_threads_codex(daemon) -> None:
    d = daemon([_note("thread/realtime/sdp", sdp=ANSWER)])
    await start_call("codex", "/w/a", OFFER, THREAD, start_instructions="on a call")
    start = next(m for m in d.sent if m.get("method") == "thread/realtime/start")
    assert start["params"]["realtimeStartInstructions"] == "on a call"


async def test_a_note_opens_the_voice_models_history(daemon) -> None:
    d = daemon([_note("thread/realtime/sdp", sdp=ANSWER)])
    await start_call("codex", "/w/a", OFFER, THREAD, note="You are the voice of X.")
    start = next(m for m in d.sent if m.get("method") == "thread/realtime/start")
    assert start["params"]["initialItems"] == [
        {"role": "developer", "text": "You are the voice of X."}
    ]


async def test_an_error_followed_by_the_answer_still_connects(daemon) -> None:
    # A call still closing on the same thread reports its own end.
    daemon(
        [
            _note("thread/realtime/closed", reason="transport_closed"),
            _note("thread/realtime/sdp", sdp=ANSWER),
        ]
    )
    assert await start_call("codex", "/w/a", OFFER, THREAD) == ANSWER


async def test_an_error_with_no_answer_fails_and_stops_the_start(
    daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_voice, "_FAILURE_GRACE_SEC", 0.05)
    d = daemon([_note("thread/realtime/error", message="requires API key auth")])
    with pytest.raises(VoiceError) as e:
        await start_call("codex", "/w/a", OFFER, THREAD)
    assert e.value.code == "failed"
    assert "thread/realtime/stop" in d.methods()


async def test_no_live_thread_is_no_agent(daemon) -> None:
    d = daemon([], threads=[{"id": "x", "cwd": "/w/b"}])
    with pytest.raises(VoiceError) as e:
        await start_call("codex", "/w/a", OFFER, THREAD)
    assert e.value.code == "no_agent"
    assert "thread/realtime/start" not in d.methods()


async def test_no_answer_in_time_is_timeout_and_stops_the_start(
    daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_voice, "VOICE_TIMEOUT_SEC", 0.1)
    d = daemon([])
    with pytest.raises(VoiceError) as e:
        await start_call("codex", "/w/a", OFFER, THREAD)
    assert e.value.code == "timeout"
    assert "thread/realtime/stop" in d.methods()


async def test_one_start_at_a_time(daemon, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_voice, "VOICE_TIMEOUT_SEC", 0.3)
    daemon([])  # the first start hangs until its timeout
    first = asyncio.create_task(start_call("codex", "/w/a", OFFER, THREAD))
    await asyncio.sleep(0.02)
    with pytest.raises(VoiceError) as e:
        await start_call("codex", "/w/a", OFFER, THREAD)
    assert e.value.code == "busy"
    with pytest.raises(VoiceError):
        await first


RELAY = "0190a3c1-2222-7333-8444-555566667777"


async def _until(cond, what: str) -> None:
    for _ in range(200):
        if cond():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"never happened: {what}")


def _reply(d: _FakeDaemon, req_id: int) -> dict[str, Any] | None:
    return next(
        (m for m in d.sent if m.get("id") == req_id and "method" not in m), None
    )


@pytest.fixture
def relay(daemon, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(codex_voice, "_relay_calls", set())
    sdp = {
        "method": "thread/realtime/sdp",
        "params": {"threadId": RELAY, "sdp": ANSWER},
    }
    d = daemon([sdp])
    d.start_id = RELAY
    return d


async def _start_relay(ask, **kw) -> str:
    return await codex_voice.start_relay_call(
        "codex",
        OFFER,
        cwd="/w/relay",
        instructions="pass words on",
        note="voice of X",
        ask=ask,
        model="small",
        **kw,
    )


async def test_a_relay_call_serves_the_agent_then_closes_on_hang_up(relay) -> None:
    d = relay
    asked: list[str] = []

    feeds: list[tuple[str, object]] = []

    async def ask(text):
        asked.append(text)
        await feeds[0][1]("reading the plan")  # the call's feed to its voice
        return "two items left"

    sdp = await _start_relay(
        ask,
        memory="User: hi",
        on_up=lambda push: feeds.append(("up", push)),
        on_down=lambda push: feeds.append(("down", push)),
    )
    assert sdp == ANSWER
    assert [kind for kind, _ in feeds] == ["up"]
    start = next(m for m in d.sent if m.get("method") == "thread/start")["params"]
    assert start["dynamicTools"][0]["name"] == "ask_agent"
    assert (start["sandbox"], start["approvalPolicy"]) == ("read-only", "never")
    assert (start["cwd"], start["model"]) == ("/w/relay", "small")
    assert start["developerInstructions"] == "pass words on"
    # Nothing that reaches past the relay: no shell, no web, no images.
    features = start["config"]["features"]
    assert features["shell_tool"] is False and features["unified_exec"] is False
    assert start["config"]["web_search"] == "disabled"
    # Nothing it doesn't need resent on every call: no coding prompt, no
    # permission/environment/apps blocks.
    assert start["baseInstructions"] == codex_voice.RELAY_BASE_INSTRUCTIONS
    assert start["config"]["include_permissions_instructions"] is False
    assert start["config"]["include_environment_context"] is False
    rt = next(m for m in d.sent if m.get("method") == "thread/realtime/start")["params"]
    assert rt["threadId"] == RELAY
    assert rt["initialItems"] == [
        {"role": "developer", "text": "voice of X"},
        {"role": "developer", "text": "User: hi"},
    ]
    # A relay thread's own startup context would be other sessions' work.
    assert rt["includeStartupContext"] is False
    assert len(codex_voice._relay_calls) == 1 and not d.closed  # held for the call

    call = {"threadId": RELAY, "turnId": "t", "callId": "c", "tool": "ask_agent"}
    await d.inbox.put(
        json.dumps(
            {
                "id": 501,
                "method": "item/tool/call",
                "params": {**call, "arguments": {"text": "status?"}},
            }
        )
    )
    await _until(lambda: _reply(d, 501), "the tool call's reply")
    assert _reply(d, 501)["result"] == {
        "contentItems": [{"type": "inputText", "text": "two items left"}],
        "success": True,
    }
    assert asked == ["status?"]
    interim = next(m for m in d.sent if m.get("method") == "thread/realtime/appendText")
    assert interim["params"]["threadId"] == RELAY
    assert interim["params"]["role"] == "user"  # data to retell, as Codex's own
    assert "reading the plan" in interim["params"]["text"]

    closed = {"method": "thread/realtime/closed", "params": {"threadId": RELAY}}
    await d.inbox.put(json.dumps(closed))
    await _until(lambda: not codex_voice._relay_calls, "the relay call to end")
    assert "thread/archive" in d.methods() and d.closed
    assert [kind for kind, _ in feeds] == ["up", "down"]
    assert feeds[0][1] is feeds[1][1]


async def test_a_relay_refuses_other_threads_and_tools(relay) -> None:
    d = relay
    ask = AsyncMock(return_value="x")
    await _start_relay(ask)
    base = {"turnId": "t", "callId": "c", "arguments": {"text": "hi"}}
    other = {**base, "threadId": "someone-else", "tool": "ask_agent"}
    shell = {**base, "threadId": RELAY, "tool": "run_shell"}
    await d.inbox.put(
        json.dumps({"id": 601, "method": "item/tool/call", "params": other})
    )
    await d.inbox.put(
        json.dumps({"id": 602, "method": "item/tool/call", "params": shell})
    )
    await d.inbox.put(
        json.dumps(
            {"id": 603, "method": "item/fileChange/requestApproval", "params": {}}
        )
    )
    await _until(lambda: all(_reply(d, i) for i in (601, 602, 603)), "three replies")
    assert "error" in _reply(d, 601) and "error" in _reply(d, 603)
    assert _reply(d, 602)["result"]["success"] is False
    ask.assert_not_awaited()
    await d.inbox.put(
        json.dumps({"method": "thread/realtime/closed", "params": {"threadId": RELAY}})
    )
    await _until(lambda: not codex_voice._relay_calls, "the relay call to end")


async def test_a_relay_start_without_an_answer_archives_its_thread(
    daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_voice, "_relay_calls", set())
    err = {
        "method": "thread/realtime/error",
        "params": {"threadId": RELAY, "message": "no"},
    }
    d = daemon([err])
    d.start_id = RELAY
    monkeypatch.setattr(codex_voice, "_FAILURE_GRACE_SEC", 0.05)
    with pytest.raises(VoiceError) as e:
        await _start_relay(AsyncMock())
    assert e.value.code == "failed"
    assert "thread/archive" in d.methods() and d.closed
    assert not codex_voice._relay_calls


async def test_one_relay_call_per_topic_and_a_cap(
    daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_voice, "_relay_calls", set())
    monkeypatch.setattr(codex_voice, "_relay_by_key", {})
    sdp = {
        "method": "thread/realtime/sdp",
        "params": {"threadId": RELAY, "sdp": ANSWER},
    }
    first = daemon([sdp])
    first.start_id = RELAY
    await _start_relay(AsyncMock(), key="@6")
    second = daemon([sdp])
    second.start_id = RELAY
    await _start_relay(AsyncMock(), key="@6")  # the phone called the topic again
    # The first call was stopped and its thread archived, not left behind.
    assert "thread/realtime/stop" in first.methods()
    assert "thread/archive" in first.methods() and first.closed
    assert len(codex_voice._relay_calls) == 1
    monkeypatch.setattr(codex_voice, "MAX_RELAY_CALLS", 1)
    daemon([sdp]).start_id = RELAY
    with pytest.raises(VoiceError) as e:
        await _start_relay(AsyncMock(), key="@7")
    assert e.value.code == "busy"
    await codex_voice.shutdown()  # the bot stopping ends what it holds
    assert "thread/realtime/stop" in second.methods() and second.closed
    assert not codex_voice._relay_calls


async def test_old_relay_threads_are_deleted_and_nothing_else(daemon) -> None:
    relay, now = "/cfg/voice-relay", time.time()
    old, fresh = now - codex_voice.RELAY_KEEP_SEC - 60, now - 3600
    d = daemon([])
    d.listing = {
        True: [  # two pages: the second must be read too
            [
                {"id": "a-old", "cwd": relay, "updatedAt": old},
                {"id": "a-fresh", "cwd": relay, "updatedAt": fresh},
            ],
            [
                {"id": "a-old2", "cwd": relay, "createdAt": old},
                {"id": "undated", "cwd": relay},
                # a Codex that ignored the filter: someone's own session
                {"id": "users", "cwd": "/home/user/project", "updatedAt": old},
            ],
        ],
        False: [[{"id": "left-live", "cwd": relay, "updatedAt": old}]],
    }
    assert await codex_voice.sweep_relays("codex", relay) == 3
    assert d.deleted == ["a-old", "a-old2", "left-live"]
    lists = [m["params"] for m in d.sent if m.get("method") == "thread/list"]
    assert all(p["cwd"] == relay for p in lists)
    assert d.closed


async def test_a_failed_listing_deletes_nothing(daemon) -> None:
    d = daemon([])
    d.listing = {True: [[{"id": "x", "cwd": "/r", "updatedAt": 0}]]}
    original = d.send

    async def refuse(raw: str) -> None:
        msg = json.loads(raw)
        if msg.get("method") == "thread/list":
            await d.inbox.put(
                json.dumps({"id": msg["id"], "error": {"message": "no such method"}})
            )
            return
        await original(raw)

    d.send = refuse  # type: ignore[method-assign]
    with pytest.raises(VoiceError):
        await codex_voice.sweep_relays("codex", "/r")
    assert d.deleted == [] and d.closed


def _relay_daemon(daemon) -> Any:
    d = daemon(
        [
            {
                "method": "thread/realtime/sdp",
                "params": {"threadId": RELAY, "sdp": ANSWER},
            }
        ]
    )
    d.start_id = RELAY
    return d


async def test_a_bot_stop_says_goodbye_a_new_call_doesnt(
    daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stopping the relay leaves the phone's voice up: unwarned, it went on
    saying «let me check» with no agent behind it."""
    monkeypatch.setattr(codex_voice, "_relay_calls", set())
    monkeypatch.setattr(codex_voice, "_relay_by_key", {})
    monkeypatch.setattr(codex_voice, "FAREWELL_SEC", 0)
    first = _relay_daemon(daemon)
    await _start_relay(AsyncMock(), key="@6")
    second = _relay_daemon(daemon)
    at_end: list[list[str]] = []  # what was sent when the call read as over
    await _start_relay(
        AsyncMock(),
        key="@6",  # that phone moved on
        on_down=lambda _p: at_end.append(second.methods()),
    )
    assert "thread/realtime/stop" in first.methods()
    assert "thread/realtime/appendText" not in first.methods()
    await codex_voice.shutdown()
    methods = second.methods()
    bye = next(
        m for m in second.sent if m.get("method") == "thread/realtime/appendText"
    )
    assert bye["params"]["threadId"] == RELAY and "restarting" in bye["params"]["text"]
    assert methods.index("thread/realtime/appendText") < methods.index(
        "thread/realtime/stop"
    )
    # Over before the goodbye lands (the phone polls then), and only once.
    [sent_then] = at_end
    assert "thread/realtime/appendText" not in sent_then


async def test_the_time_cap_says_goodbye_too(
    daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_voice, "_relay_calls", set())
    monkeypatch.setattr(codex_voice, "FAREWELL_SEC", 0)
    monkeypatch.setattr(codex_voice, "RELAY_CALL_MAX_SEC", 0.2)
    d = _relay_daemon(daemon)
    await _start_relay(AsyncMock())
    await _until(lambda: d.closed, "the capped call closed")
    methods = d.methods()
    bye = next(m for m in d.sent if m.get("method") == "thread/realtime/appendText")
    assert "two-hour" in bye["params"]["text"]
    assert methods.index("thread/realtime/appendText") < methods.index(
        "thread/realtime/stop"
    )


async def test_no_daemon_behind_the_proxy_is_no_codex(tmp_path) -> None:
    # A real process, as `codex app-server proxy` acts without a daemon: it
    # says so on stderr and quits before any handshake reply.
    proxy = tmp_path / "codex"
    proxy.write_text("#!/bin/sh\necho 'Error: failed to connect' >&2\nexit 1\n")
    proxy.chmod(0o755)
    with pytest.raises(VoiceError) as e:
        await start_call(str(proxy), "/w/a", OFFER)
    assert e.value.code == "no_codex"


async def test_a_daemon_that_refuses_the_handshake_is_failed(tmp_path) -> None:
    proxy = tmp_path / "codex"
    proxy.write_text(
        "#!/bin/sh\nread line\n"
        "printf 'HTTP/1.1 403 Forbidden\\r\\nContent-Length: 0\\r\\n\\r\\n'\n"
        "sleep 0.2\n"
    )
    proxy.chmod(0o755)
    with pytest.raises(VoiceError) as e:
        await start_call(str(proxy), "/w/a", OFFER)
    assert e.value.code == "failed"
