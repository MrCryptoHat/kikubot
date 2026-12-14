"""Shared pre-send pipeline for user-originated text (typed or transcribed).

Every path that delivers the user's words to an agent must make the same
checks before send_to_window: route a free-form answer into an open
AskUserQuestion, refuse to type into any other interactive widget (the
TUI eats the characters and Enter activates the highlighted option —
e.g. silently grants a permission), and prepend the once-per-session
voice directive. text_handler and voice_handler both call this; keeping
the sequence in one place is what stops the voice path from drifting
behind the text path again.

A message a widget blocks is HELD, not bounced, when the caller passes
``bot``: it waits in the agent's line and goes out once the dialog is
answered, and every message after it joins the same line, so the agent
gets them in the order they were sent. Bouncing them («send it again»)
lost every message and file sent while a permission prompt was up.

``forward_pending_text`` is the same pipeline for the topic's *stashed
first* message — the one typed before the topic had a binding, delivered
right after the bind. It exists because a just-created window is the one
moment the pane is most likely to hold a widget nobody has seen yet.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from telegram import Bot, ReplyParameters

from ..i18n import tr
from ..session import session_manager
from ..config import config
from ..terminal_parser import extract_interactive_content, is_login_widget
from ..voice import build_on_directive, off_directive
from .ask_question_router import try_route_to_text_option
from .interactive_ui import handle_interactive_ui
from .message_sender import safe_reply, safe_send
from . import inbound_order, quiet_turn
from .reaction_emit import arm as arm_reaction_ack

logger = logging.getLogger(__name__)

# How long held messages wait for the dialog in front of them, and how often
# the pane is re-checked. Generous: the user may be away from the phone, and
# the alternative to waiting is dropping messages they already sent.
HELD_WAIT_SEC = 3600.0
HELD_POLL_SEC = 2.0

# Widgets a message ANSWERS rather than waits behind: the question's own text
# field and the sign-in code field. With messages held, a new one still goes
# there — held behind the very screen it answers, it would wait forever.
_ANSWERED_BY_TEXT = ("AskUserQuestion", "LoginPrompt")


@dataclass
class _HeldMessage:
    user_id: int
    thread_id: int | None
    text: str
    ack_chat_id: int | None
    ack_message_id: int | None


# binding -> messages waiting behind a dialog, in the order they were sent.
# A binding is here exactly while its flush task runs.
_held: dict[str, list[_HeldMessage]] = {}

# Strong refs to the flush tasks (asyncio only holds weak ones — an
# unreferenced task can be garbage-collected mid-wait).
_flush_tasks: set[asyncio.Task[None]] = set()


async def deliver_user_text(
    user_id: int,
    thread_id: int | None,
    wid: str,
    text: str,
    *,
    ack_chat_id: int | None = None,
    ack_message_id: int | None = None,
    bot: Bot | None = None,
) -> tuple[str, str]:
    """Route, guard, and send one user message to the bound agent.

    Returns ``(status, detail)``:
      - ``("routed", "")``          — typed into an AskUserQuestion text
                                      option and submitted
      - ``("held", note)``          — a dialog is on screen (or earlier
                                      messages wait behind one): the message
                                      goes out once it is answered. ``note``
                                      is non-empty when this message opened
                                      the wait — tell the user once, with
                                      ``held_note(note)``. Only with ``bot``.
      - ``("blocked_no_text_option", "")``
                                    — AskUserQuestion without a free-form
                                      field; caller warns the user (without
                                      ``bot`` only)
      - ``("blocked_widget", name)`` — another interactive widget is on
                                      screen; caller warns the user, the
                                      message was NOT delivered. With ``bot``
                                      only for ``ask:<code>``: the recorded
                                      question took the text and refused it
      - ``("sent", "")``            — delivered via send_to_window
      - ``("error", message)``      — send failed; detail is user-facing
    """
    # Earlier messages of this topic (a voice note still transcribing, a photo
    # still downloading) go first: the user sent them first.
    await inbound_order.wait_turn()
    # The user is talking to this agent now: a quiet turn it was in must not
    # hold back the reply to them.
    quiet_turn.release(wid)
    msg = _HeldMessage(user_id, thread_id, text, ack_chat_id, ack_message_id)

    if bot is not None and _held.get(wid) and not await _screen_takes_text(wid):
        # Earlier messages wait behind a dialog: this one goes after them.
        return _hold(bot, wid, msg, "")

    status, detail = await _deliver(wid, msg, answer=True)
    if bot is not None and (
        status == "blocked_no_text_option"
        or (status == "blocked_widget" and not detail.startswith("ask:"))
    ):
        return _hold(bot, wid, msg, detail or "no_text_option")
    return status, detail


async def _screen_takes_text(wid: str) -> bool:
    """Is the pane showing a widget a typed message answers?"""
    pane = await session_manager.capture_pane(wid)
    content = extract_interactive_content(pane) if pane else None
    return content is not None and content.name in _ANSWERED_BY_TEXT


async def _deliver(wid: str, msg: _HeldMessage, *, answer: bool) -> tuple[str, str]:
    """Guard, then send. ``answer=False`` is for a held message: it was
    written before whatever is on screen now, so it answers no question and
    fills no field — any widget makes it wait."""
    blocked = await _widget_in_the_way(wid, msg.text, answer=answer)
    if blocked is not None:
        return blocked

    # Voice mode: announce state change to Claude's session once, not per
    # message. Prepend as a system-style directive so it reads as context
    # for the user's actual text that follows.
    text = msg.text
    directive = session_manager.consume_voice_directive(msg.user_id, msg.thread_id)
    if directive == "on":
        text = f"{build_on_directive()}\n\n---\n{text}"
    elif directive == "off":
        text = f"{off_directive()}\n\n---\n{text}"

    ok, err = await session_manager.send_to_window(wid, text)
    if not ok and config.auto_resume_agents:
        # A stopped / dead container agent wakes on the message itself and
        # gets it, instead of the "bring it back?" keyboard.
        from .agent_restart import wake_docker_agent

        if await wake_docker_agent(wid):
            # The guard above read the dead pane. A resumed big session can
            # open on the resume dialog, whose preselect («Resume from
            # summary») a blind Enter would take: compacted, message lost.
            blocked = await _widget_in_the_way(wid, msg.text, answer=answer)
            if blocked is not None:
                return blocked
            ok, err = await session_manager.send_to_window(wid, text)
    if ok:
        # Reaction-ack (opt-in via /react): the message reached the agent's pane.
        # Arm a pending 👀 here in the shared seam (so typed and voice behave
        # identically); the status poll fires it once this window's input queue
        # drains — i.e. when the agent actually takes the message into context,
        # not while it's still buffered behind a running turn.
        if (
            msg.ack_chat_id is not None
            and msg.ack_message_id is not None
            and session_manager.is_reaction_ack_enabled()
        ):
            arm_reaction_ack(wid, msg.ack_chat_id, msg.ack_message_id)
        return "sent", ""
    return "error", err


async def _widget_in_the_way(
    wid: str, text: str, *, answer: bool
) -> tuple[str, str] | None:
    """The blocked status when a widget keeps ``text`` from being typed, else
    None. ``answer``: an AskUserQuestion takes the text as its answer."""
    if not answer:
        pane = await session_manager.capture_pane(wid)
        content = extract_interactive_content(pane) if pane else None
        if content is not None:
            return "blocked_widget", content.name or "unknown"
        return None
    routed, route_reason = await try_route_to_text_option(wid, text)
    if routed:
        return "routed", ""
    if route_reason == "no_text_option":
        return "blocked_no_text_option", ""
    if route_reason and route_reason.startswith("blocking_widget:"):
        return "blocked_widget", route_reason.split(":", 1)[1]
    return None


def _hold(bot: Bot, wid: str, msg: _HeldMessage, reason: str) -> tuple[str, str]:
    """Put ``msg`` in ``wid``'s line; start the flush if it opens the line."""
    line = _held.get(wid)
    opened = line is None
    if line is None:
        line = _held[wid] = []
        task = asyncio.create_task(_flush_when_free(bot, wid))
        _flush_tasks.add(task)
        task.add_done_callback(_flush_tasks.discard)
    line.append(msg)
    logger.info(
        "Message held — %s (wid=%s, %d waiting)",
        reason or "earlier ones wait",
        wid,
        len(line),
    )
    return "held", reason if opened else ""


def held_note(detail: str) -> str | None:
    """What to tell the user about a held message: once, for the message
    that opened the wait (``detail`` non-empty); None for the ones after."""
    if not detail:
        return None
    if detail == "no_text_option":
        return tr("bot.held_no_text_option")
    if is_login_widget(detail):
        return tr("bot.pending_login")
    return tr("bot.held_for_dialog")


async def _flush_when_free(bot: Bot, wid: str) -> None:
    """Deliver ``wid``'s held messages in order once no widget is up.

    Polls the pane itself rather than riding the 1 s status loop, so the
    whole hold-and-deliver story lives in one file.
    """
    deadline = time.monotonic() + HELD_WAIT_SEC
    try:
        while line := _held.get(wid):
            if time.monotonic() >= deadline:
                logger.info(
                    "Held messages timed out behind a dialog (wid=%s, %d)",
                    wid,
                    len(line),
                )
                await _say_undelivered(bot, line)
                return
            await asyncio.sleep(HELD_POLL_SEC)
            while line:
                msg = line[0]
                # The topic can be rebound while we wait (unbind, /bind <agent>,
                # a re-created window). Delivering to the remembered wid would
                # then put the user's message in front of a DIFFERENT agent.
                binding = session_manager.resolve_binding(msg.user_id, msg.thread_id)
                if binding is None or binding[1] != wid:
                    logger.info("Held message dropped — topic rebound (wid=%s)", wid)
                    line.pop(0)
                    continue
                status, detail = await _deliver(wid, msg, answer=False)
                if status == "blocked_widget":
                    break  # the dialog is still (or again) up
                line.pop(0)
                if status == "error":
                    logger.warning("Held message failed (wid=%s): %s", wid, detail)
                    await safe_send(
                        bot,
                        session_manager.resolve_chat_id(msg.user_id, msg.thread_id),
                        tr("bot.pending_send_failed", err=detail),
                        message_thread_id=msg.thread_id,
                    )
                else:
                    logger.info("Held message delivered after the dialog (wid=%s)", wid)
    finally:
        _held.pop(wid, None)


async def _say_undelivered(bot: Bot, line: list[_HeldMessage]) -> None:
    """One notice for the messages that never went out, on the first of them."""
    first = line[0]
    reply = (
        ReplyParameters(first.ack_message_id, allow_sending_without_reply=True)
        if first.ack_message_id is not None
        else None
    )
    await safe_send(
        bot,
        session_manager.resolve_chat_id(first.user_id, first.thread_id),
        tr("bot.pending_undelivered")
        if len(line) == 1
        else tr("bot.held_undelivered", n=len(line)),
        message_thread_id=first.thread_id,
        reply_parameters=reply,
    )


async def report_delivery_failure(
    bot: Bot,
    message: Any,
    user_id: int,
    thread_id: int | None,
    wid: str,
    detail: str,
) -> None:
    """Answer a send that failed — with the way back when one exists.

    A container agent whose in-container tmux session is gone (a docker
    restart takes every sibling with it) is recoverable without touching the
    topic, so the user gets the revive offer instead of a bare
    «Failed to send keys (docker)» they can do nothing with. Everything else
    reports the error as before.
    """
    from .agent_restart import offer_docker_revive

    if session_manager._is_docker_binding(
        wid
    ) and not await session_manager.docker_agent_running(wid):
        chat_id = session_manager.resolve_chat_id(user_id, thread_id)
        if await offer_docker_revive(bot, chat_id, thread_id, wid):
            return
    if message is not None:
        await safe_reply(message, f"❌ {detail}")


async def forward_pending_text(
    bot: Bot,
    user_id: int,
    thread_id: int | None,
    wid: str,
    text: str,
) -> str:
    """Deliver the topic's stashed first message to a just-bound window.

    Same guard as every other user message (``deliver_user_text``), which
    is the whole point: a freshly launched agent may open on a widget
    instead of the prompt box — Claude Code's resume-cost dialog on
    ``--resume``, the folder-trust prompt, a sign-in screen — and typing
    into one discards the characters while the trailing Enter activates
    the *preselected* option. On the resume dialog that option is «Resume
    from summary», so the blind send used to compact away the very
    context the user had just asked to resume (operator report,
    2026-08-19).

    Blocked ⇒ the widget is surfaced (photo + ↑↓⏎ keyboard) and the text
    is held, delivered as soon as the user answers it — dropping a message
    the user already sent would just move the surprise.

    Returns the ``deliver_user_text`` status of the FIRST attempt.
    """
    status, detail = await deliver_user_text(user_id, thread_id, wid, text, bot=bot)
    if status in ("sent", "routed"):
        return status

    chat_id = session_manager.resolve_chat_id(user_id, thread_id)
    if status == "error":
        logger.warning("Pending forward failed (wid=%s): %s", wid, detail)
        await safe_send(
            bot,
            chat_id,
            tr("bot.pending_send_failed", err=detail),
            message_thread_id=thread_id,
        )
        return status

    if status != "held":
        # The agent's recorded question refused it (ask:<code>): a first
        # message wasn't meant as that answer, so it waits like any other.
        _, detail = _hold(
            bot, wid, _HeldMessage(user_id, thread_id, text, None, None), detail
        )
    await handle_interactive_ui(bot, user_id, wid, thread_id)
    note = held_note(detail)
    if note:
        await safe_send(bot, chat_id, note, message_thread_id=thread_id)
    return status
