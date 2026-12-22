"""Voice calls through Codex: trades a phone's WebRTC offer for the answer.

The phone (a custom Telegram client) sends a WebRTC SDP offer; kikubot attaches
it to a Codex thread and hands back Codex's answer SDP. Audio then flows
phone <-> OpenAI directly, billed to the Codex login's ChatGPT plan. The voice
model passes the user's requests to that thread, and Codex runs them there.

Two ways in:

- ``start_call``: a Codex topic. The call attaches to the topic's own thread,
  and kikubot holds no part of it: it ends when the phone hangs up.
- ``start_relay_call``: any other agent (Claude Code). Codex can only hand a
  call's requests to a Codex thread, so kikubot starts a relay thread whose
  one tool, ``ask_agent``, comes back to kikubot as a request; the caller's
  ``ask`` passes it to the agent and returns its answer. kikubot keeps that
  connection open for the call and closes it, archiving the relay thread,
  once Codex reports the call closed (or after ``RELAY_CALL_MAX_SEC``).

Speaks Codex's app-server protocol (JSON-RPC over WebSocket) to the local
daemon through ``codex app-server proxy`` on a socketpair. The daemon's socket
path moves between versions; the proxy finds it.

What the voice model knows: Codex hands it the thread's recent turns and a
map of the machine (its "startup context"). The caller's ``note`` adds whose
voice it is. Without that, asked where it runs, the model answered by itself
as a generic cloud assistant.

Transport ``webrtc`` is the one Codex runs on a ChatGPT login; ``websocket``
needs an API key. The realtime methods are EXPERIMENTAL and Codex updates
itself: when calls break after an update, diff
``codex app-server generate-json-schema --experimental`` for ``thread/realtime/*``
and ``DynamicToolSpec`` (the log names the Codex build and the realtime events
it saw). Verified 2026-12-20 on Codex 0.179.0. A relay thread can't be
isolated from Codex's built-in tools (realtime refuses explicit isolation), so
it runs read-only with each tool that reaches past it switched off
(``_RELAY_CONFIG``) and is told to use nothing else. Contract with the phone:
docs/voice-format.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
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
# A relay call Codex never reports closed is ended after this.
RELAY_CALL_MAX_SEC = 2 * 3600.0
# Each relay call holds a proxy process and a loaded thread for its length.
MAX_RELAY_CALLS = 4
# Stopping a relay closes Codex's side of the call, not the phone's line to
# OpenAI: the voice talks on with no agent behind it, answering «let me
# check» to every request (2026-12-20, a call cut by a bot restart). So a
# call the bot ends tells the voice first, and gives it this long to speak.
FAREWELL_SEC = 2.0
_BOT_STOPPING = "bot stopping"  # the cancel message shutdown() sends
_BYE_RESTART = (
    "[BACKEND] The bot that links this call to the agent is restarting: from"
    " now on nothing you pass on reaches the agent. Tell the user in one short"
    " sentence that this call has to end and to call again in a minute."
)
_BYE_TIME_CAP = (
    "[BACKEND] This call has reached its two-hour limit: from now on nothing"
    " you pass on reaches the agent. Tell the user in one short sentence that"
    " this call has to end and to call again."
)

ASK_TOOL = "ask_agent"
_ASK_TOOL_SPEC = {
    "type": "function",
    "name": ASK_TOOL,
    # Codex calls it from generated JavaScript, where the result is a plain
    # string. A relay that took it for an object (`r.content`) printed
    # nothing, and the voice heard an empty answer.
    "description": (
        "Ask the user's agent. Pass the user's request in their own words. "
        "Returns a plain string: the agent's answer, or what keeps it from "
        "answering. Print it whole as it is, e.g. text(r)."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "the user's request, verbatim"}
        },
        "required": ["text"],
        "additionalProperties": False,
    },
}

# Passes an agent's interim text to the voice while its answer is pending.
Progress = Callable[[str], Awaitable[None]]

# A relay thread's settings: no deep thinking (it only passes words on), and
# none of Codex's tools that reach past the relay. Explicit isolation is
# refused for a thread that runs a call, so these switch them off one by one:
# shell (exec_command, write_stdin), web, reading images, image generation,
# memories, skills. What stays can't reach out: JavaScript without files or
# network, a clock, goals, apply_patch (the sandbox is read-only), and
# sub-agents, which inherit all of this (verified on Codex 0.179.0: a spawned
# one had no shell either).
#
# The include_* switches and the short base prompt (RELAY_BASE_INSTRUCTIONS)
# cut what every model call resends: Codex's built-in coding prompt (~18k
# characters) and its permission, environment, apps and collaboration
# blocks. Measured on Codex 0.179 + gpt-6-luna: ~25k tokens per request down
# to ~16k, every request still passed on. The include_* keys aren't in the
# config reference; re-check them when the canary reports a Codex update.
# What stays is Codex's global AGENTS.md, which no key turns off.
_RELAY_CONFIG: dict[str, Any] = {
    "model_reasoning_effort": "low",
    "include_permissions_instructions": False,
    "include_environment_context": False,
    "include_apps_instructions": False,
    "include_collaboration_mode_instructions": False,
    "features": {
        "shell_tool": False,
        "unified_exec": False,
        "view_image": False,
        "web_search_request": False,
        "standalone_web_search": False,
        "image_generation": False,
        "memories": False,
        "request_permissions_tool": False,
        "tool_suggest": False,
        "apps": False,
    },
    "web_search": "disabled",
    "skills": {"enabled": False, "include_instructions": False},
}

# Replaces Codex's built-in prompt in a relay thread (thread/start
# `baseInstructions`); what to do is in the developer instructions.
RELAY_BASE_INSTRUCTIONS = (
    "You are a relay inside a voice call. A voice model hands you the user's"
    " requests; you pass each one to the user's agent with the ask_agent tool"
    " and return the agent's answer. Follow the developer instructions exactly."
    " Reply in plain text, never with code or markdown."
)

# Realtime notifications carry only a threadId: two starts on one thread
# could swap answers, so one start at a time across the whole bot.
_start_lock = asyncio.Lock()
# Strong refs to the relay calls kikubot holds open (asyncio keeps weak ones),
# and the call each key (a topic's binding) has: one per topic.
_relay_calls: set[asyncio.Task[None]] = set()
_relay_by_key: dict[str, asyncio.Task[None]] = {}


class VoiceError(Exception):
    """A start that ends without an answer. ``code`` goes to the phone as is."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def is_sdp_offer(text: str) -> bool:
    return text.startswith("v=0")


def _text_result(text: str, ok: bool) -> dict[str, Any]:
    return {"contentItems": [{"type": "inputText", "text": text}], "success": ok}


class _AppServer:
    """One app-server connection: replies, realtime notifications, requests.

    A reader task sorts what arrives: replies wake their ``call``, realtime
    notifications go to ``realtime``, and requests from Codex (a relay's tool
    calls) go to ``serve`` each in its own task, since an answer can take
    minutes. A request ``serve`` doesn't take is refused.
    """

    def __init__(
        self,
        codex_bin: str,
        serve: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]
        | None = None,
    ) -> None:
        self.codex_bin = codex_bin
        self.serve = serve
        self.user_agent = "?"
        self.realtime: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.seen: list[str] = []  # realtime methods, for the log
        self.closed = asyncio.Event()
        self._ours, self._theirs = socket.socketpair()
        self._proc: asyncio.subprocess.Process | None = None
        self._ws: Any = None
        self._next_id = 0
        self._waiting: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._drain: asyncio.Task[None] | None = None
        self._served: set[asyncio.Task[None]] = set()
        # The proxy's stderr, read as it comes (a pipe nobody reads fills up
        # within a long call and stalls the proxy); its tail goes to the log.
        self._stderr_tail = b""

    async def open(self) -> None:
        self._proc = await asyncio.create_subprocess_exec(
            self.codex_bin,
            "app-server",
            "proxy",
            stdin=self._theirs.fileno(),
            stdout=self._theirs.fileno(),
            stderr=asyncio.subprocess.PIPE,
            cwd="/",
        )
        self._theirs.close()
        if self._proc.stderr is not None:
            self._drain = asyncio.create_task(self._drain_stderr(self._proc.stderr))
        try:
            self._ws = await websockets.connect(
                "ws://localhost/",
                sock=self._ours,
                max_size=8 * 1024 * 1024,
                close_timeout=1,
            )
        except (
            OSError,
            EOFError,
            websockets.InvalidMessage,
            websockets.ConnectionClosed,
        ) as e:
            # The proxy quit before any HTTP reply: no daemon behind it. A
            # daemon that answers and refuses raises other errors (`failed`).
            raise VoiceError("no_codex", f"no Codex daemon: {e}") from None
        self._reader = asyncio.create_task(self._read())
        init = await self.call(
            "initialize",
            {
                "clientInfo": {"name": "kikubot-voice", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        self.user_agent = str(init.get("userAgent", "?"))
        await self._ws.send(json.dumps({"method": "initialized"}))

    async def _read(self) -> None:
        try:
            while True:
                msg = json.loads(await self._ws.recv())
                if "method" in msg and "id" in msg:
                    task = asyncio.create_task(self._answer(msg))
                    self._served.add(task)
                    task.add_done_callback(self._served.discard)
                elif "id" in msg:
                    fut = self._waiting.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
                elif str(msg.get("method", "")).startswith("thread/realtime/"):
                    self.seen.append(msg["method"])
                    self.realtime.put_nowait(msg)
        except (websockets.WebSocketException, OSError, ValueError):
            pass  # the connection is gone; callers see `closed`
        finally:
            self.closed.set()
            for fut in self._waiting.values():
                if not fut.done():
                    fut.set_exception(VoiceError("failed", "codex connection closed"))

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(4096):
            self._stderr_tail = (self._stderr_tail + chunk)[-400:]

    async def _answer(self, req: dict[str, Any]) -> None:
        result = None
        if self.serve is not None:
            try:
                result = await self.serve(str(req["method"]), req.get("params") or {})
            except Exception:
                logger.exception("voice: serving %s failed", req.get("method"))
        reply: dict[str, Any] = {"id": req["id"]}
        if result is None:
            reply["error"] = {"code": -32601, "message": "not supported by this client"}
        else:
            reply["result"] = result
        try:
            await self._ws.send(json.dumps(reply))
        except (websockets.WebSocketException, OSError):
            pass

    async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self.closed.is_set():
            raise VoiceError("failed", "codex connection closed")
        self._next_id += 1
        my_id = self._next_id
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiting[my_id] = fut
        await self._ws.send(
            json.dumps({"id": my_id, "method": method, "params": params})
        )
        msg = await fut
        if "error" in msg:
            err = msg["error"]
            detail = err.get("message", "") if isinstance(err, dict) else err
            raise VoiceError("failed", f"{method}: {str(detail)[:300]}")
        result = msg.get("result")
        return result if isinstance(result, dict) else {}

    async def close(self, *, log_stderr: bool = False) -> None:
        for task in list(self._served):
            task.cancel()
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except asyncio.CancelledError:
                pass
        if self._ws is not None:
            await self._ws.close()
        self._ours.close()
        if self._theirs.fileno() != -1:
            self._theirs.close()
        proc = self._proc
        if proc is None:
            return
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except asyncio.TimeoutError:
                proc.kill()
        if self._drain is not None:
            try:
                await asyncio.wait_for(self._drain, 2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._drain.cancel()
        tail = self._stderr_tail.decode(errors="replace").strip()
        if log_stderr and tail:
            logger.warning("voice: codex proxy stderr: %s", tail)


async def _locked(start: Callable[[], Awaitable[str]]) -> str:
    if _start_lock.locked():
        raise VoiceError("busy")
    async with _start_lock:
        try:
            return await asyncio.wait_for(start(), VOICE_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            raise VoiceError("timeout") from None
        except (OSError, websockets.WebSocketException) as e:
            raise VoiceError("failed", f"codex unreachable: {e}") from None


async def start_call(
    codex_bin: str,
    cwd: str,
    offer_sdp: str,
    thread_id: str | None = None,
    note: str | None = None,
    start_instructions: str = "",
) -> str:
    """Attach a call to the topic's live Codex thread; return the answer SDP.

    ``thread_id`` is the session id kikubot tracks for the window (it IS the
    app-server thread id); ``cwd`` finds the thread when that one isn't
    loaded. ``note`` opens the voice model's own history as a developer
    message: Codex gives it the thread's recent turns, not whose voice it is.
    ``start_instructions`` go to the thread's own Codex model as the call
    starts (``realtimeStartInstructions``). Raises ``VoiceError`` with ``busy``,
    ``no_agent``, ``no_codex``, ``timeout`` or ``failed``.
    """
    return await _locked(
        lambda: _direct(codex_bin, cwd, offer_sdp, thread_id, note, start_instructions)
    )


async def start_relay_call(
    codex_bin: str,
    offer_sdp: str,
    *,
    cwd: str,
    instructions: str,
    note: str,
    ask: Callable[[str], Awaitable[str]],
    model: str = "",
    memory: str = "",
    on_up: Callable[[Progress], None] | None = None,
    on_down: Callable[[Progress], None] | None = None,
    key: str = "",
) -> str:
    """Start a call on a fresh relay thread; return the answer SDP.

    Every request the voice hands over reaches ``ask`` (the user's words),
    each in its own task, and its return goes back to the voice. What the
    ``Progress`` handed to ``on_up`` passes on reaches the voice as context:
    it can tell the user what the agent is doing, though it doesn't speak up
    by itself; ``on_down`` gets the same when the call ends. ``memory``
    follows ``note`` among the voice's opening items, in place of Codex's own
    startup context: a relay thread has no history of its own, so that
    context was other sessions' recent work, and the voice answered from it.

    A new call with the same ``key`` (a topic's binding) ends the one before;
    past ``MAX_RELAY_CALLS`` at once, a start is ``busy``. The connection
    stays open in the background until the call closes. ``cwd`` is the
    relay's own (empty) folder, ``instructions`` its developer instructions.
    Raises ``VoiceError`` with ``busy``, ``no_codex``, ``timeout`` or ``failed``.
    """
    old = _relay_by_key.get(key) if key else None
    if old is not None and not old.done():
        old.cancel()  # the phone called again: the first call is over
        await asyncio.wait([old], timeout=8)
    if len(_relay_calls) >= MAX_RELAY_CALLS:
        raise VoiceError("busy", f"{len(_relay_calls)} relay calls up")
    return await _locked(
        lambda: _relay(
            codex_bin,
            offer_sdp,
            cwd,
            instructions,
            [note, memory],
            ask,
            model,
            on_up,
            on_down,
            key,
        )
    )


async def shutdown() -> None:
    """End every relay call the bot holds: stop it, archive its thread."""
    tasks = [t for t in _relay_calls if not t.done()]
    for task in tasks:
        task.cancel(_BOT_STOPPING)
    if tasks:
        await asyncio.wait(tasks, timeout=10)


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


async def _attach(
    srv: _AppServer,
    target: str,
    offer_sdp: str,
    notes: list[str],
    *,
    startup_context: bool = True,
    start_instructions: str = "",
) -> str:
    """``thread/realtime/start`` on ``target``; the answer SDP Codex sends back.

    ``notes`` open the voice model's history as developer items. A start that
    never reached an answer is stopped, so no half-started call stays on the
    thread.
    """
    start: dict[str, Any] = {
        "threadId": target,
        "outputModality": "audio",
        "version": "v3",  # initialItems need v3
        "voiceSessionId": str(uuid.uuid4()).upper(),
        "transport": {"type": "webrtc", "sdp": offer_sdp},
    }
    items = [{"role": "developer", "text": n} for n in notes if n]
    if items:
        start["initialItems"] = items
    if not startup_context:
        start["includeStartupContext"] = False
    if start_instructions:
        start["realtimeStartInstructions"] = start_instructions
    started = False
    try:
        await srv.call("thread/realtime/start", start)
        started = True
        failure = ""
        fail_at: float | None = None
        loop = asyncio.get_running_loop()
        while True:
            if srv.closed.is_set():
                raise VoiceError("failed", "codex connection closed")
            if fail_at is not None and loop.time() >= fail_at:
                raise VoiceError("failed", failure[:300])
            wait = (
                1.0 if fail_at is None else max(min(fail_at - loop.time(), 1.0), 0.01)
            )
            try:
                msg = await asyncio.wait_for(srv.realtime.get(), wait)
            except asyncio.TimeoutError:
                continue
            params = msg.get("params") or {}
            if params.get("threadId") != target:
                continue
            method = msg.get("method")
            if method == "thread/realtime/sdp" and params.get("sdp"):
                logger.info("voice: call attached to Codex thread %s", target)
                return str(params["sdp"])
            if fail_at is None and method in (
                "thread/realtime/error",
                "thread/realtime/closed",
            ):
                failure = str(params.get("message") or params.get("reason") or method)
                fail_at = loop.time() + _FAILURE_GRACE_SEC
    except BaseException:
        if started and not srv.closed.is_set():
            try:
                await asyncio.wait_for(
                    srv.call("thread/realtime/stop", {"threadId": target}), 2
                )
            except Exception:
                pass
        raise


async def _direct(
    codex_bin: str,
    cwd: str,
    offer_sdp: str,
    thread_id: str | None,
    note: str | None,
    start_instructions: str,
) -> str:
    srv = _AppServer(codex_bin)
    answered = False
    try:
        await srv.open()
        # Loaded threads = running sessions. thread/list would miss a fresh
        # session that has no turns yet.
        threads = []
        for tid in (await srv.call("thread/loaded/list", {})).get("data") or []:
            read = await srv.call(
                "thread/read", {"threadId": tid, "includeTurns": False}
            )
            if isinstance(read.get("thread"), dict):
                threads.append(read["thread"])
        thread = _pick_thread(threads, cwd, thread_id)
        if thread is None:
            raise VoiceError("no_agent", f"no live Codex thread in {cwd}")
        sdp = await _attach(
            srv,
            str(thread["id"]),
            offer_sdp,
            [note or ""],
            start_instructions=start_instructions,
        )
        answered = True
        return sdp
    except asyncio.CancelledError:  # the overall timeout
        logger.error(
            "voice: no answer SDP from %s; realtime events seen: %s",
            srv.user_agent,
            srv.seen,
        )
        raise
    except VoiceError as e:
        logger.warning("voice: %s (%s; realtime seen: %s)", e, srv.user_agent, srv.seen)
        raise
    finally:
        await srv.close(log_stderr=not answered)


async def _relay(
    codex_bin: str,
    offer_sdp: str,
    cwd: str,
    instructions: str,
    notes: list[str],
    ask: Callable[[str], Awaitable[str]],
    model: str,
    on_up: Callable[[Progress], None] | None,
    on_down: Callable[[Progress], None] | None,
    key: str = "",
) -> str:
    relay_id = ""

    async def progress(text: str) -> None:
        try:
            await srv.call(
                "thread/realtime/appendText",
                {
                    "threadId": relay_id,
                    # As Codex's own handoffs arrive: a [BACKEND] user item,
                    # data to retell, not instructions (developer role).
                    "role": "user",
                    "text": f"[BACKEND] The agent wrote in its topic: {text}",
                },
            )
        except VoiceError as e:
            logger.info("voice: interim text not passed on: %s", e)

    async def serve(method: str, params: dict[str, Any]) -> dict[str, Any] | None:
        if (
            method != "item/tool/call"
            or not relay_id
            or params.get("threadId") != relay_id
        ):
            return None
        if params.get("tool") != ASK_TOOL:
            return _text_result(f"No such tool; use {ASK_TOOL}.", False)
        args = params.get("arguments")
        text = str(args.get("text") or "").strip() if isinstance(args, dict) else ""
        if not text:
            return _text_result("Nothing was asked.", False)
        return _text_result(await ask(text), True)

    srv = _AppServer(codex_bin, serve)
    handed_over = False
    try:
        await srv.open()
        params: dict[str, Any] = {
            "cwd": cwd,
            "sandbox": "read-only",
            "approvalPolicy": "never",
            "baseInstructions": RELAY_BASE_INSTRUCTIONS,
            "developerInstructions": instructions,
            "dynamicTools": [_ASK_TOOL_SPEC],
            "config": _RELAY_CONFIG,
        }
        if model:
            params["model"] = model
        started = await srv.call("thread/start", params)
        relay_id = str((started.get("thread") or {}).get("id") or "")
        if not relay_id:
            raise VoiceError("failed", "thread/start returned no thread id")
        sdp = await _attach(srv, relay_id, offer_sdp, notes, startup_context=False)
        if on_up is not None:
            on_up(progress)
        down = (lambda: on_down(progress)) if on_down is not None else None
        task = asyncio.create_task(_hold(srv, relay_id, down))
        # Let it start: a task cancelled before its first step never runs its
        # `finally`, and a call ended that early would leave its thread up.
        await asyncio.sleep(0)
        _relay_calls.add(task)
        task.add_done_callback(_relay_calls.discard)
        if key:
            _relay_by_key[key] = task
            task.add_done_callback(
                lambda t: (
                    _relay_by_key.pop(key, None)
                    if _relay_by_key.get(key) is t
                    else None
                )
            )
        handed_over = True
        return sdp
    except asyncio.CancelledError:
        logger.error(
            "voice: no answer SDP for a relay call from %s; realtime seen: %s",
            srv.user_agent,
            srv.seen,
        )
        raise
    except VoiceError as e:
        logger.warning(
            "voice: relay %s (%s; realtime seen: %s)", e, srv.user_agent, srv.seen
        )
        raise
    finally:
        if not handed_over:
            if relay_id:
                await _archive(srv, relay_id)
            await srv.close(log_stderr=True)


async def _farewell(srv: _AppServer, relay_id: str, text: str) -> None:
    """Have the voice tell the user the call is ending (see FAREWELL_SEC)."""
    try:
        await asyncio.wait_for(
            srv.call(
                "thread/realtime/appendText",
                {"threadId": relay_id, "role": "user", "text": text},
            ),
            3,
        )
        await asyncio.sleep(FAREWELL_SEC)
    except Exception as e:
        logger.info("voice: relay %s farewell not passed on: %s", relay_id, e)


async def _stop(srv: _AppServer, relay_id: str) -> None:
    try:
        await asyncio.wait_for(
            srv.call("thread/realtime/stop", {"threadId": relay_id}), 5
        )
    except Exception:
        pass


async def _archive(srv: _AppServer, relay_id: str) -> None:
    """Archive a finished relay thread so the daemon doesn't keep it loaded."""
    try:
        await asyncio.wait_for(srv.call("thread/archive", {"threadId": relay_id}), 5)
    except Exception as e:
        logger.info("voice: relay thread %s not archived: %s", relay_id, e)


# An archived relay thread still holds its call's whole text: everything the
# user said, the voice's replies, the opening note with the topic's recent
# conversation. Kept this long after its last change, to look into a call
# that went wrong, then deleted. `thread/delete` takes the rollout file, the
# thread's history rows and its log lines (checked on Codex 0.179).
RELAY_KEEP_SEC = 7 * 24 * 3600
_SWEEP_CALL_SEC = 30.0


async def sweep_relays(
    codex_bin: str, cwd: str, *, keep_sec: float = RELAY_KEEP_SEC
) -> int:
    """Delete relay threads in ``cwd`` unchanged for ``keep_sec``; their count.

    Live ones too: a bot killed mid-call never archived its relay. A call
    lasts at most RELAY_CALL_MAX_SEC, far under the keep, so a running one
    is never old enough. Every thread's own cwd is checked again before it
    goes: a Codex that ignored the filter must not cost the user a session.
    """
    cutoff = time.time() - keep_sec
    srv = _AppServer(codex_bin)
    deleted = 0
    try:
        await srv.open()
        for archived in (True, False):
            old: list[str] = []
            cursor: str | None = None
            while True:
                params: dict[str, Any] = {"archived": archived, "cwd": cwd}
                if cursor:
                    params["cursor"] = cursor
                page = await asyncio.wait_for(
                    srv.call("thread/list", params), _SWEEP_CALL_SEC
                )
                for t in page.get("data") or []:
                    if not isinstance(t, dict) or t.get("cwd") != cwd:
                        continue
                    when = t.get("updatedAt") or t.get("createdAt")
                    if t.get("id") and isinstance(when, int | float) and when < cutoff:
                        old.append(str(t["id"]))
                cursor = page.get("nextCursor") or None
                if not cursor:
                    break
            for tid in old:  # after the listing: deleting shifts its pages
                await asyncio.wait_for(
                    srv.call("thread/delete", {"threadId": tid}), _SWEEP_CALL_SEC
                )
                deleted += 1
    finally:
        await srv.close()
    return deleted


async def _hold(
    srv: _AppServer, relay_id: str, ended: Callable[[], object] | None = None
) -> None:
    """Keep a relay call's connection until Codex reports the call closed.

    Cancelled (the bot stopping, or the same topic calling again), it stops
    the call first: an archived thread alone would leave the voice talking
    to a relay nobody serves. A bot stopping and the time cap say goodbye
    through the voice before that (FAREWELL_SEC). ``ended`` runs once, and
    before a goodbye: the phone polls the call's state when the goodbye
    lands, and must already read it as over.
    """
    gone = False

    def end() -> None:
        nonlocal gone
        if not gone and ended is not None:
            gone = True
            ended()

    t0 = time.monotonic()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + RELAY_CALL_MAX_SEC
    reason = "reached the time cap"
    try:
        while loop.time() < deadline:
            if srv.closed.is_set():
                reason = "lost its codex connection"
                break
            try:
                msg = await asyncio.wait_for(
                    srv.realtime.get(), min(5.0, max(deadline - loop.time(), 0.01))
                )
            except asyncio.TimeoutError:
                continue
            params = msg.get("params") or {}
            if (
                params.get("threadId") == relay_id
                and msg.get("method") == "thread/realtime/closed"
            ):
                reason = "ended"
                break
        else:
            end()
            await _farewell(srv, relay_id, _BYE_TIME_CAP)
            await _stop(srv, relay_id)
    except asyncio.CancelledError as e:
        reason = "was stopped by the bot"
        # The same topic calling again needs no goodbye: that phone has
        # moved on to the new call.
        if e.args and e.args[0] == _BOT_STOPPING:
            end()
            await _farewell(srv, relay_id, _BYE_RESTART)
        await _stop(srv, relay_id)
        raise
    finally:
        end()
        await _archive(srv, relay_id)
        await srv.close()
        logger.info(
            "voice: relay call on %s %s after %.0f s",
            relay_id,
            reason,
            time.monotonic() - t0,
        )
