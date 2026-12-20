"""A voice call's requests to a Claude Code agent, and the agent's answers back.

A Claude Code session can't take a call itself, so a call from its topic runs
on a Codex relay thread (``codex_voice.start_relay_call``). The relay hands
each request to :func:`ask`, which types it into the agent's pane through the
normal delivery path, marked :data:`VOICE_MARKER`, and waits for the turn it
starts. Each text the agent writes on the way reaches the voice as context
at once (it can say what the agent is doing if asked); the turn's last text
is the answer. All of them reach the topic as usual. The request itself is
posted silently in the topic, so the topic keeps the whole conversation: the
marked prompt is never shown there.

The voice starts the call knowing the topic's recent conversation
(:func:`recent_history`) and gets each text the agent writes during the call
(:func:`watch`), so it answers what that already settles by itself and only
the rest waits on the agent.

Turn start is the marked prompt reaching the transcript (it may wait behind a
running turn). Turn end is the runtime's own mark in the transcript
(``AgentRuntime.turn_ended``), read after the transcript has been still for
:data:`SETTLE_SEC`; only a runtime whose transcript has none falls back to
an idle pane. The pane alone was wrong: while the agent thought, a status
line the parser didn't know read as idle, the call got «no answer» 8 s in,
and the voice made one up. An answer that takes longer than
:data:`ASK_TIMEOUT_SEC` is left to the topic.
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
from ..config import config
from .quiet_turn import QUIET_TURN_MARKER
from ..inject.core import sanitize_inject_text
from ..runtimes import get_runtime
from ..session import session_manager
from ..terminal_parser import is_interactive_ui
from .delivery import deliver_user_text
from .message_sender import safe_send

if TYPE_CHECKING:
    from telegram import Bot

    from ..session_monitor import NewMessage

logger = logging.getLogger(__name__)

# Opens every prompt a call types, so the agent knows it is spoken to and the
# monitor lets the prompt through to mark the turn's start.
VOICE_MARKER = "(voice call)"
SETTLE_SEC = 3.0
ASK_TIMEOUT_SEC = 120.0
POLL_SEC = 0.5
# The voice retells, it doesn't read out: past this only the start goes on.
MAX_ANSWER_CHARS = 6000
_NEEDLE_CHARS = 80
# How much of the transcript's end is read for the turn's end mark: one
# entry with a big tool result can be most of it.
_TAIL_BYTES = 1024 * 1024
# The topic's recent conversation the voice starts with. Codex caps a call's
# opening items at about 8k tokens, the note included.
HISTORY_CHARS = 10000
_HISTORY_MESSAGE_CHARS = 1500
_HISTORY_TAIL_BYTES = 2 * 1024 * 1024


@dataclass
class _Ask:
    needle: str  # the request as it shows in the transcript, squashed
    last_event: float = field(default_factory=time.monotonic)
    started: bool = False
    texts: list[str] = field(default_factory=list)


# binding -> the request in flight there (one at a time per agent).
_asks: dict[str, _Ask] = {}
# binding -> the voice of a call on it, for the agent's texts outside a request.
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
    ask = _asks.get(wid)
    if ask is not None:
        ask.last_event = time.monotonic()
        if msg.role == "user" and ask.needle in _squash(msg.text):
            ask.started = True
            ask.texts.clear()
        elif (
            ask.started
            and msg.role == "assistant"
            and msg.content_type == "text"
            and msg.text.strip()
        ):
            ask.texts.append(msg.text.strip())
    push = _watchers.get(wid)
    if (
        push is not None
        and ask is None  # within a request its own texts go on as interim
        and msg.role == "assistant"
        and msg.content_type == "text"
        and msg.text.strip()
    ):
        task = asyncio.ensure_future(push(msg.text.strip()[:MAX_ANSWER_CHARS]))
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
        " with text(r), then reply with exactly that text, never an empty reply. Never use any other tool, never read files or run"
        " commands, and never answer by yourself: only the agent knows the"
        " user's work."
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


def _answer(ask: _Ask, tail: str) -> str:
    # The earlier texts went to the voice as they came; the last one answers.
    text = ask.texts[-1] if ask.texts else ""
    if len(text) > MAX_ANSWER_CHARS:  # an answer leads with its point
        text = text[:MAX_ANSWER_CHARS] + "…"
    if not text:
        text = "The agent wrote no answer."
    return f"{text}\n\n({tail})" if tail else text


def _read_tail(path: Path) -> tuple[int, str]:
    with open(path, "rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(size - _TAIL_BYTES, 0))
        return size, f.read().decode("utf-8", errors="replace")


async def _turn_ended(
    wid: str, seen: dict[Path, tuple[int, bool | None, str | None]]
) -> tuple[bool | None, str | None]:
    """The runtime's end-of-turn mark in the transcript, and the text the turn
    ended with; ``(None, None)``: no mark to go by.

    Read again only once the file has grown (``seen`` holds the last size and
    verdict per file): a long turn is polled every half second.
    """
    rt = get_runtime(session_manager.window_runtime(wid))
    path = session_manager.resolve_session_file_for_window(wid)
    if path is None:
        return None, None
    try:
        size = path.stat().st_size
        if path in seen and seen[path][0] == size:
            return seen[path][1], seen[path][2]
        size, tail = await asyncio.to_thread(_read_tail, path)
    except OSError:
        return None, None
    verdict = rt.turn_ended(tail)
    final = rt.turn_final_text(tail) if verdict else None
    seen[path] = (size, verdict, final)
    return verdict, final


async def _wait_turn(wid: str, ask: _Ask, progress: Progress | None) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ASK_TIMEOUT_SEC
    passed = 0  # texts already passed on as interim
    ended_at: float | None = None  # when the transcript first showed the end
    seen: dict[Path, tuple[int, bool | None, str | None]] = {}
    while loop.time() < deadline:
        await asyncio.sleep(POLL_SEC)
        if progress is not None:
            while passed < len(ask.texts) - 1:  # the last may still be the answer
                await progress(ask.texts[passed])
                passed += 1
        if not ask.started:
            continue
        settled = time.monotonic() - ask.last_event >= SETTLE_SEC
        pane = await session_manager.capture_pane(wid) if settled else None
        if pane and is_interactive_ui(pane):
            return _answer(ask, "The agent now waits for a decision in its topic.")
        ended, final = await _turn_ended(wid, seen)
        if ended and final:  # straight from the transcript: no monitor poll
            ask.texts = [*ask.texts[:passed], final]
            return _answer(ask, "")
        if ended is None:  # no mark in this runtime's transcript: the pane
            if settled and not session_manager.is_agent_working(wid, pane):
                return _answer(ask, "")
            continue
        if not ended:
            ended_at = None
            continue
        # The end mark is written with the last text; the monitor reads the
        # file on its own schedule, so give it one poll to pass that text on.
        now = time.monotonic()
        if ended_at is None:
            ended_at = now
        if now - ended_at >= config.monitor_poll_interval + 0.5:
            return _answer(ask, "")
    if not ask.started:
        return (
            "The agent hasn't taken the request yet: it is busy with something"
            " else. Its answer will come in its topic."
        )
    return _answer(ask, "The agent is still working; the rest will come in its topic.")


async def ask(
    bot: "Bot",
    user_id: int,
    thread_id: int,
    wid: str,
    request: str,
    *,
    progress: Progress | None = None,
) -> str:
    """Pass one request from the call to the agent; return what it answered."""
    request = sanitize_inject_text(request).strip()
    if not request:
        return "Nothing was asked."
    if wid in _asks:
        return "The agent is still on the previous request; ask again once it answers."
    entry = _Ask(needle=_squash(request)[:_NEEDLE_CHARS])
    _asks[wid] = entry
    try:
        await safe_send(
            bot,
            session_manager.resolve_chat_id(user_id, thread_id),
            tr("voicecall.asked", text=request),
            message_thread_id=thread_id,
            disable_notification=True,
        )
        status, detail = await deliver_user_text(
            user_id, thread_id, wid, f"{VOICE_MARKER} {request}", bot=bot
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
        answer = await _wait_turn(wid, entry, progress)
        logger.info(
            "voice: answer from %s after %.1f s: %d chars",
            wid,
            time.monotonic() - t0,
            len(answer),
        )
        return answer
    finally:
        _asks.pop(wid, None)
