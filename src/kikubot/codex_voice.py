"""Voice calls with a live Codex session: trades a phone's WebRTC offer for the answer.

The phone (a custom Telegram client) sends a WebRTC SDP offer; kikubot attaches
it to the Codex thread a topic runs and hands back Codex's answer SDP. Audio
then flows phone <-> OpenAI directly, billed to the Codex login's ChatGPT plan,
and the voice model passes questions to that thread itself. kikubot holds no
part of the call: it ends when the phone closes its peer connection.

Speaks Codex's app-server protocol (JSON-RPC over WebSocket) to the local
daemon through ``codex app-server proxy`` on a socketpair. The daemon's socket
path moves between versions; the proxy finds it. Sends only read-only lookups,
``thread/realtime/start`` and, when a start never reached an answer,
``thread/realtime/stop``.

What the voice model knows: Codex hands it the thread's recent turns and a
map of the machine (its "startup context"). The caller's ``note`` adds whose
voice it is. Without that, asked where it runs, the model answered by itself
as a generic cloud assistant.

Transport ``webrtc`` is the one Codex runs on a ChatGPT login; ``websocket``
needs an API key. The realtime methods are EXPERIMENTAL and Codex updates
itself: when calls break after an update, diff
``codex app-server generate-json-schema --experimental`` for ``thread/realtime/*``
(the log names the Codex build and the realtime events it saw).
Verified 2026-12-20 on Codex 0.179.0. Contract with the phone: docs/voice-format.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import uuid
from typing import Any

import websockets

logger = logging.getLogger(__name__)

# Whole start, offer in -> answer out; past it the phone gets `timeout`.
VOICE_TIMEOUT_SEC = 30.0
# A WebRTC offer is 2-6 KB; anything near this is not one.
MAX_OFFER_BYTES = 64 * 1024
# error/closed may belong to another call on the same thread (one still
# closing), so a failure only counts if no answer follows within this.
_FAILURE_GRACE_SEC = 3.0

# Realtime notifications carry only a threadId: two starts in flight could
# swap answers, so one at a time across the whole bot.
_start_lock = asyncio.Lock()


class VoiceError(Exception):
    """A start that ends without an answer. ``code`` goes to the phone as is."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def is_sdp_offer(text: str) -> bool:
    return text.startswith("v=0")


async def start_call(
    codex_bin: str,
    cwd: str,
    offer_sdp: str,
    thread_id: str | None = None,
    note: str | None = None,
) -> str:
    """Attach a call to the topic's live Codex thread; return the answer SDP.

    ``thread_id`` is the session id kikubot tracks for the window (it IS the
    app-server thread id); ``cwd`` finds the thread when that one isn't
    loaded. ``note`` opens the voice model's own history as a developer
    message: Codex gives it the thread's recent turns, not whose voice it is.
    Raises ``VoiceError`` with ``busy``, ``no_agent``, ``timeout`` or
    ``failed``.
    """
    if _start_lock.locked():
        raise VoiceError("busy")
    async with _start_lock:
        try:
            return await asyncio.wait_for(
                _start(codex_bin, cwd, offer_sdp, thread_id, note), VOICE_TIMEOUT_SEC
            )
        except asyncio.TimeoutError:
            raise VoiceError("timeout") from None
        except (OSError, websockets.WebSocketException) as e:
            raise VoiceError("failed", f"codex unreachable: {e}") from None


def _pick_thread(
    threads: list[dict[str, Any]], cwd: str, thread_id: str | None
) -> dict[str, Any] | None:
    """The topic's thread among the daemon's loaded ones.

    Its own id first; else the newest top-level thread in its folder
    (realpath: a folder reached through a symlink is the same folder). Never
    an ephemeral, a sub-agent's (``parentThreadId``) or a side thread
    (``attachedToThreadId``).
    """
    top = [
        t
        for t in threads
        if not t.get("ephemeral")
        and not t.get("parentThreadId")
        and not t.get("attachedToThreadId")
    ]
    if thread_id:
        for t in top:
            if t.get("id") == thread_id:
                return t
    want = os.path.realpath(cwd)
    same = [t for t in top if t.get("cwd") and os.path.realpath(str(t["cwd"])) == want]
    if not same:
        return None
    same.sort(key=lambda t: t.get("updatedAt") or 0, reverse=True)
    if len(same) > 1:
        logger.warning(
            "voice: %d live Codex threads in %s, newest wins: %s",
            len(same),
            cwd,
            [t.get("id") for t in same],
        )
    return same[0]


async def _start(
    codex_bin: str, cwd: str, offer_sdp: str, thread_id: str | None, note: str | None
) -> str:
    ours, theirs = socket.socketpair()
    proc: asyncio.subprocess.Process | None = None
    ws: Any = None
    target: str | None = None
    started = answered = False
    user_agent = "?"
    realtime: list[dict[str, Any]] = []  # kept even when they come before a reply
    seen: list[str] = []  # realtime methods, for the log when no answer comes
    try:
        proc = await asyncio.create_subprocess_exec(
            codex_bin,
            "app-server",
            "proxy",
            stdin=theirs.fileno(),
            stdout=theirs.fileno(),
            stderr=asyncio.subprocess.PIPE,
            cwd="/",
        )
        theirs.close()
        ws = await websockets.connect(
            "ws://localhost/", sock=ours, max_size=8 * 1024 * 1024, close_timeout=1
        )
        next_id = 0

        def keep(msg: dict[str, Any]) -> None:
            method = str(msg.get("method", ""))
            if method.startswith("thread/realtime/"):
                realtime.append(msg)
                seen.append(method)

        async def call(method: str, params: dict[str, Any]) -> dict[str, Any]:
            nonlocal next_id
            next_id += 1
            my_id = next_id
            await ws.send(json.dumps({"id": my_id, "method": method, "params": params}))
            while True:
                msg = json.loads(await ws.recv())
                if msg.get("id") == my_id and "method" not in msg:
                    if "error" in msg:
                        err = msg["error"]
                        detail = (
                            err.get("message", "") if isinstance(err, dict) else err
                        )
                        raise VoiceError("failed", f"{method}: {str(detail)[:300]}")
                    result = msg.get("result")
                    return result if isinstance(result, dict) else {}
                keep(msg)

        init = await call(
            "initialize",
            {
                "clientInfo": {"name": "kikubot-voice", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        user_agent = str(init.get("userAgent", "?"))
        await ws.send(json.dumps({"method": "initialized"}))

        # Loaded threads = running sessions. thread/list would miss a fresh
        # session that has no turns yet.
        threads = []
        for tid in (await call("thread/loaded/list", {})).get("data") or []:
            read = await call("thread/read", {"threadId": tid, "includeTurns": False})
            if isinstance(read.get("thread"), dict):
                threads.append(read["thread"])
        thread = _pick_thread(threads, cwd, thread_id)
        if thread is None:
            raise VoiceError("no_agent", f"no live Codex thread in {cwd}")
        target = str(thread["id"])

        start: dict[str, Any] = {
            "threadId": target,
            "outputModality": "audio",
            "version": "v3",  # initialItems need v3
            "voiceSessionId": str(uuid.uuid4()).upper(),
            "transport": {"type": "webrtc", "sdp": offer_sdp},
        }
        if note:
            start["initialItems"] = [{"role": "developer", "text": note}]
        await call("thread/realtime/start", start)
        started = True
        failure: str | None = None
        fail_at: float | None = None
        loop = asyncio.get_running_loop()
        while True:
            while realtime:
                msg = realtime.pop(0)
                params = msg.get("params") or {}
                if params.get("threadId") != target:
                    continue
                method = msg.get("method")
                if method == "thread/realtime/sdp" and params.get("sdp"):
                    answered = True
                    logger.info("voice: call attached to Codex thread %s", target)
                    return str(params["sdp"])
                if failure is None and method in (
                    "thread/realtime/error",
                    "thread/realtime/closed",
                ):
                    failure = str(
                        params.get("message") or params.get("reason") or method
                    )
                    fail_at = loop.time() + _FAILURE_GRACE_SEC
            wait = None if fail_at is None else max(fail_at - loop.time(), 0)
            if wait == 0:
                raise VoiceError("failed", str(failure)[:300])
            try:
                raw = await asyncio.wait_for(ws.recv(), wait)
            except asyncio.TimeoutError:
                continue
            keep(json.loads(raw))
    except asyncio.CancelledError:  # the overall timeout
        logger.error(
            "voice: no answer SDP from %s; realtime events seen: %s", user_agent, seen
        )
        raise
    except VoiceError as e:
        logger.warning("voice: %s (%s; realtime seen: %s)", e, user_agent, seen)
        raise
    finally:
        if started and not answered and ws is not None:
            try:  # don't leave a half-started call on the agent's thread
                await asyncio.wait_for(
                    ws.send(
                        json.dumps(
                            {
                                "id": 9999,
                                "method": "thread/realtime/stop",
                                "params": {"threadId": target},
                            }
                        )
                    ),
                    2,
                )
            except Exception:
                pass
        if ws is not None:
            await ws.close()
        ours.close()
        if theirs.fileno() != -1:
            theirs.close()
        if proc is not None:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 3)
                except asyncio.TimeoutError:
                    proc.kill()
            if not answered and proc.stderr is not None:
                tail = (await proc.stderr.read())[-400:].decode(errors="replace")
                if tail.strip():
                    logger.warning("voice: codex proxy stderr: %s", tail.strip())
