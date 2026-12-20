"""A voice call's requests to a Claude Code agent, and the agent's answers back.

A Claude Code session can't take a call itself, so a call from its topic runs
on a Codex relay thread (``codex_voice.start_relay_call``). The relay hands
each request to :func:`ask`, which types it into the agent's pane through the
normal delivery path, marked :data:`VOICE_MARKER`, and waits for the turn it
starts. Each text the agent writes on the way reaches the voice as context
at once (it can say what the agent is doing if asked); the turn's last text
is the answer. All of them reach the topic as usual. The request itself is posted silently in the topic, so the topic keeps
the whole conversation: the marked prompt is never shown there.

Turn start is the marked prompt reaching the transcript (it may wait behind a
running turn); turn end is inferred as in quiet_turn.py: an idle pane and a
transcript still for :data:`SETTLE_SEC`. An answer that takes longer than
:data:`ASK_TIMEOUT_SEC` is left to the topic.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..codex_voice import Progress
from ..i18n import tr
from ..inject.core import sanitize_inject_text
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


@dataclass
class _Ask:
    needle: str  # the request as it shows in the transcript, squashed
    last_event: float = field(default_factory=time.monotonic)
    started: bool = False
    texts: list[str] = field(default_factory=list)


# binding -> the request in flight there (one at a time per agent).
_asks: dict[str, _Ask] = {}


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
    return msg.role == "user" and is_voice_prompt(msg.text)


def relay_instructions(agent: str) -> str:
    """Developer instructions of the relay thread: pass words on, nothing else."""
    return (
        f"You relay a voice conversation to the user's agent «{agent}». For every"
        f" request, call ask_agent once with the user's words, verbatim and whole,"
        " and reply with exactly what it returns. Never use any other tool, never"
        " read files or run commands, and never answer by yourself: only the agent"
        " knows the user's work."
    )


def voice_note(agent: str, host: str, folder: str) -> str:
    """Who the voice speaks for, opening the voice model's history."""
    return (
        f"You are the voice of the Claude Code agent «{agent}», which runs on the"
        f" machine «{host}» in {folder}. The backend passes each request to that"
        " agent and returns its answer; its work also shows in its Telegram topic."
        " Questions about yourself, where you run, what you are working on or did,"
        " and the machine or its files go to the backend: never answer them from"
        " general knowledge. Keep answers short and never read out code, tables or"
        " long lists."
    )


def _answer(ask: _Ask, tail: str) -> str:
    # The earlier texts went to the voice as they came; the last one answers.
    text = ask.texts[-1] if ask.texts else ""
    if len(text) > MAX_ANSWER_CHARS:  # an answer leads with its point
        text = text[:MAX_ANSWER_CHARS] + "…"
    if not text:
        text = "The agent wrote no answer."
    return f"{text}\n\n({tail})" if tail else text


async def _wait_turn(wid: str, ask: _Ask, progress: Progress | None) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ASK_TIMEOUT_SEC
    passed = 0  # texts already passed on as interim
    while loop.time() < deadline:
        await asyncio.sleep(POLL_SEC)
        if progress is not None:
            while passed < len(ask.texts) - 1:  # the last may still be the answer
                await progress(ask.texts[passed])
                passed += 1
        if not ask.started or time.monotonic() - ask.last_event < SETTLE_SEC:
            continue
        pane = await session_manager.capture_pane(wid)
        if pane and is_interactive_ui(pane):
            return _answer(ask, "The agent now waits for a decision in its topic.")
        if session_manager.is_agent_working(wid, pane):
            continue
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
        return await _wait_turn(wid, entry, progress)
    finally:
        _asks.pop(wid, None)
