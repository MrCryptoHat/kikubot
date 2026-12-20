"""A voice call's requests to a Claude Code agent, and the agent's answers back.

A Claude Code session can't take a call itself, so a call from its topic runs
on a Codex relay thread (``codex_voice.start_relay_call``). The relay hands
each request to :func:`ask`, which types it into the agent's pane at once
through the normal delivery path, marked :data:`VOICE_MARKER`: an agent at
work queues it as it does any message, and a second request needn't wait
for the first. The request is also posted silently in the topic, so the
topic keeps the whole conversation; the marked prompt is never shown there.

Each request's answer is found in the transcript by its own prompt
(``AgentRuntime.turn_result``): the text the turn that took it ended with.
Queued prompts may be joined into one turn; then they share one answer, and
a request whose answer already went out says so. Every text the agent writes
during the call reaches the voice as context (:func:`watch`), and the voice
starts the call knowing the topic's recent conversation
(:func:`recent_history`), so it answers what that already settles by itself.

The turn's end is the runtime's own mark in the transcript, never the pane
alone: while the agent thought, a status line the parser didn't know read as
idle, the call got «no answer» 8 s in, and the voice made one up. Only a
request typed into an open question (no prompt of its own) and a runtime
without marks go by the pane and the monitor's texts. An answer that takes
longer than :data:`ASK_TIMEOUT_SEC` is left to the topic.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ..codex_voice import Progress
from ..i18n import tr
from ..inject.core import sanitize_inject_text
from ..runtimes import TurnResult, get_runtime
from ..session import session_manager
from ..terminal_parser import is_interactive_ui
from .delivery import deliver_user_text
from .message_sender import safe_send
from .quiet_turn import QUIET_TURN_MARKER

if TYPE_CHECKING:
    from telegram import Bot

    from ..session_monitor import NewMessage

logger = logging.getLogger(__name__)

# Opens every prompt a call types, so the agent knows it is spoken to and the
# monitor lets the prompt through to mark the turn's start.
VOICE_MARKER = "(voice call)"
# What an agent needs to know about calls, sent with each call's first
# request only: in the agent's standing instructions it cost every session
# context, and a call's first prompt is where it is needed (a new call
# repeats it, so it outlives a compaction). A Codex topic's session gets the
# same through the call's start instructions (handlers/voice_call.py).
CALL_HINT = (
    "This is the user speaking on a voice call: a voice model passes their"
    " requests and retells your answers, so answer short and speakable, the"
    " point first. What that voice should know about this agent (how to say"
    " names, its tone, what not to read aloud) goes in .kikubot/voice.md in"
    " your working folder, up to 2,000 characters: write it there when the"
    " user asks for voice instructions."
)
SETTLE_SEC = 3.0
ASK_TIMEOUT_SEC = 120.0
POLL_SEC = 0.5
# The voice retells, it doesn't read out: past this only the start goes on.
MAX_ANSWER_CHARS = 6000
_NEEDLE_CHARS = 80
# How much of the transcript's end is searched for a request's turn: one
# entry with a big tool result can be most of it.
_TAIL_BYTES = 1024 * 1024
# The topic's recent conversation the voice starts with. Codex caps a call's
# opening items at about 8k tokens, the note included.
HISTORY_CHARS = 10000
# A request answered by a turn that already answered another one within this
# says so instead of sending the voice the same text again.
_SHARED_ANSWER_SEC = 300.0
_HISTORY_MESSAGE_CHARS = 1500
_HISTORY_TAIL_BYTES = 2 * 1024 * 1024


@dataclass
class _Ask:
    needle: str  # the request as it shows in the transcript, squashed
    # For the pane fallback only: the monitor's events since the prompt.
    last_event: float = field(default_factory=time.monotonic)
    started: bool = False
    texts: list[str] = field(default_factory=list)


# binding -> the requests in flight there, oldest first.
_asks: dict[str, list[_Ask]] = {}
# binding -> the last answer sent to the voice, and when.
_answered: dict[str, tuple[str, float]] = {}
# binding -> the voice of a call on it, for every text the agent writes.
_watchers: dict[str, Progress] = {}
_pushes: set[asyncio.Future[None]] = set()


def watch(wid: str, push: Progress) -> None:
    """A call is up on ``wid``: pass every text the agent writes to its voice."""
    _watchers[wid] = push


def unwatch(wid: str, push: Progress) -> None:
    if _watchers.get(wid) is push:
        del _watchers[wid]


def _squash(text: str) -> str:
    return " ".join(text.split())


def is_voice_prompt(text: str) -> bool:
    return text.lstrip().startswith(VOICE_MARKER)


def observe(wid: str, msg: "NewMessage") -> bool:
    """Feed one transcript event of ``wid``. True: a call's prompt, not shown."""
    text = msg.text.strip()
    for ask in _asks.get(wid, ()):
        ask.last_event = time.monotonic()
        if msg.role == "user" and ask.needle in _squash(msg.text):
            ask.started = True
            ask.texts.clear()
        elif (
            ask.started
            and msg.role == "assistant"
            and msg.content_type == "text"
            and text
        ):
            ask.texts.append(text)
    push = _watchers.get(wid)
    if (
        push is not None
        and msg.role == "assistant"
        and msg.content_type == "text"
        and text
    ):
        task = asyncio.ensure_future(push(text[:MAX_ANSWER_CHARS]))
        _pushes.add(task)
        task.add_done_callback(_pushes.discard)
    return msg.role == "user" and is_voice_prompt(msg.text)


async def recent_history(wid: str) -> str:
    """The topic's latest exchanges, oldest first, for the voice's memory."""
    path = session_manager.resolve_session_file_for_window(wid)
    start = 0
    if path is not None:
        try:
            start = max(path.stat().st_size - _HISTORY_TAIL_BYTES, 0)
        except OSError:
            return ""
    messages, _ = await session_manager.get_recent_messages(wid, start_byte=start)
    lines: list[str] = []
    total = 0
    for m in reversed(messages):
        text = str(m.get("text") or "").strip()
        if m.get("content_type") != "text" or not text:
            continue
        user = m.get("role") == "user"
        if user and text.startswith(QUIET_TURN_MARKER):
            continue  # a wake-up the user never saw
        if user and is_voice_prompt(text):
            text = text.lstrip()[len(VOICE_MARKER) :].strip()
            text = text.removeprefix(CALL_HINT).strip()
        if len(text) > _HISTORY_MESSAGE_CHARS:
            text = text[:_HISTORY_MESSAGE_CHARS] + "…"
        line = f"{'User' if user else 'Agent'}: {text}"
        if total + len(line) > HISTORY_CHARS:
            break
        lines.append(line)
        total += len(line)
    return "\n\n".join(reversed(lines))


def relay_instructions(agent: str) -> str:
    """Developer instructions of the relay thread: pass words on, nothing else."""
    return (
        f"You relay a voice conversation to the user's agent «{agent}». For every"
        " request, call ask_agent once with what the user asks now, in their own"
        " words. Leave out the call's transcript and the voice's own lines; add"
        " a few words from earlier only when the request makes no sense without"
        " them. ask_agent returns a plain string, not an object: print all of it"
        " with text(r), then reply with exactly that text, never an empty reply."
        " Never use any other tool, never start other agents, never read files"
        " or run commands, and never answer by yourself: only the agent knows"
        " the user's work."
    )


def voice_note(agent: str, host: str, folder: str) -> str:
    """Who the voice speaks for, opening the voice model's history."""
    return (
        f"You are the voice of the Claude Code agent «{agent}», which runs on the"
        f" machine «{host}» in {folder}. The backend passes each request to that"
        " agent and returns its answer; its work also shows in its Telegram topic."
        " Your memory is the next item: the topic's recent conversation. Every"
        " text the agent writes during the call reaches you as a [BACKEND] item."
        " Answer by yourself only small talk and what that memory already"
        " settles: what was done, decided or planned as of its last messages."
        " Everything else goes to the backend: any task, the current state of"
        " files, code or the machine, and anything the memory doesn't settle."
        " Never guess past it. While the backend works, say at most that you are"
        " asking, and retell its answer when it comes. Keep answers short and"
        " never read out code, tables or long lists."
    )


def voice_memory(history: str) -> str:
    """The note's companion item: the topic's recent conversation."""
    if not history:
        return "The topic has no conversation yet."
    return (
        "The agent's Telegram topic, latest messages, oldest first."
        " «User» is the person you talk to, «Agent» the agent you speak for."
        " It is background for your answers: don't read it out or carry it"
        " on, and wait for the user to speak first.\n\n" + history
    )


def _answer(wid: str, text: str, tail: str = "") -> str:
    if len(text) > MAX_ANSWER_CHARS:  # an answer leads with its point
        text = text[:MAX_ANSWER_CHARS] + "…"
    if not text:
        text = "The agent wrote no answer."
    elif not tail:
        last, when = _answered.get(wid, ("", 0.0))
        if text == last and time.monotonic() - when < _SHARED_ANSWER_SEC:
            return "The agent answered this together with the previous request."
        _answered[wid] = (text, time.monotonic())
    return f"{text}\n\n({tail})" if tail else text


def _read_tail(path: Path) -> tuple[int, str]:
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(size - _TAIL_BYTES, 0))
        return size, f.read().decode("utf-8", errors="replace")


async def _turn_result(
    wid: str, needle: str, seen: dict[Path, tuple[int, TurnResult | None]]
) -> TurnResult | None:
    """Where the request's turn stands; ``None``: the transcript doesn't say.

    Read again only once the file has grown (``seen`` holds the last size and
    result per file): a long turn is polled every half second.
    """
    rt = get_runtime(session_manager.window_runtime(wid))
    path = session_manager.resolve_session_file_for_window(wid)
    if path is None:
        return None
    try:
        size = path.stat().st_size
        if path in seen and seen[path][0] == size:
            return seen[path][1]
        size, tail = await asyncio.to_thread(_read_tail, path)
    except OSError:
        return None
    result = rt.turn_result(tail, needle)
    seen[path] = (size, result)
    return result


async def _by_pane(wid: str, ask: _Ask) -> str | None:
    """The fallback's verdict: the answer once the pane is idle, else None."""
    if not ask.started or time.monotonic() - ask.last_event < SETTLE_SEC:
        return None
    pane = await session_manager.capture_pane(wid)
    if pane and is_interactive_ui(pane):
        return _answer(wid, ask.texts[-1] if ask.texts else "", _DIALOG)
    if session_manager.is_agent_working(wid, pane):
        return None
    return _answer(wid, ask.texts[-1] if ask.texts else "")


_DIALOG = "The agent now waits for a decision in its topic."


async def _wait(wid: str, ask: _Ask, *, by_pane: bool) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ASK_TIMEOUT_SEC
    seen: dict[Path, tuple[int, TurnResult | None]] = {}
    result: TurnResult | None = None
    while loop.time() < deadline:
        await asyncio.sleep(POLL_SEC)
        result = None if by_pane else await _turn_result(wid, ask.needle, seen)
        if result is None:
            verdict = await _by_pane(wid, ask)
            if verdict is not None:
                return verdict
            continue
        if result.ended:
            return _answer(wid, result.text)
        # A dialog mid-turn (a permission prompt) holds the turn open.
        if result.found and time.monotonic() - ask.last_event >= SETTLE_SEC:
            pane = await session_manager.capture_pane(wid)
            if pane and is_interactive_ui(pane):
                return _answer(wid, result.text, _DIALOG)
    if not (result.found if result is not None else ask.started):
        return (
            "The agent hasn't taken the request yet: it is busy with something"
            " else. Its answer will come in its topic."
        )
    text = result.text if result is not None else (ask.texts[-1] if ask.texts else "")
    return _answer(
        wid, text, "The agent is still working; the rest will come in its topic."
    )


async def ask(
    bot: "Bot",
    user_id: int,
    thread_id: int,
    wid: str,
    request: str,
    *,
    first: bool = False,
) -> str:
    """Pass one request from the call to the agent; return what it answered.

    The call's ``first`` request carries :data:`CALL_HINT`.
    """
    request = sanitize_inject_text(request).strip()
    if not request:
        return "Nothing was asked."
    entry = _Ask(needle=_squash(request)[:_NEEDLE_CHARS])
    _asks.setdefault(wid, []).append(entry)
    try:
        await safe_send(
            bot,
            session_manager.resolve_chat_id(user_id, thread_id),
            tr("voicecall.asked", text=request),
            message_thread_id=thread_id,
            disable_notification=True,
        )
        status, detail = await deliver_user_text(
            user_id,
            thread_id,
            wid,
            f"{VOICE_MARKER} {CALL_HINT}\n\n{request}"
            if first
            else f"{VOICE_MARKER} {request}",
            bot=bot,
        )
        logger.info("voice: request to %s: %s %s", wid, status, detail)
        if status == "held":
            return (
                "A dialog is open in the agent's topic. The request goes to the"
                " agent once it is answered there, and the reply will come there."
            )
        if status == "routed":  # typed into the agent's open question
            entry.started = True
        elif status != "sent":
            return f"The request didn't reach the agent ({status}: {detail})."
        t0 = time.monotonic()
        answer = await _wait(wid, entry, by_pane=status == "routed")
        logger.info(
            "voice: answer from %s after %.1f s: %d chars",
            wid,
            time.monotonic() - t0,
            len(answer),
        )
        return answer
    finally:
        asks = _asks.get(wid, [])
        if entry in asks:
            asks.remove(entry)
        if not asks:
            _asks.pop(wid, None)
