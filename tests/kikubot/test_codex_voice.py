"""Tests for codex_voice — the app-server conversation behind a voice call."""

import asyncio
import json
from typing import Any

import pytest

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
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.closed = False

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.sent.append(msg)
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:
            return  # a notification (initialized)
        result: dict[str, Any] = {}
        if method == "initialize":
            result = {"userAgent": "codex-test/0"}
        elif method == "thread/loaded/list":
            result = {"data": [t["id"] for t in self.threads]}
        elif method == "thread/read":
            tid = msg["params"]["threadId"]
            result = {"thread": next(t for t in self.threads if t["id"] == tid)}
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
