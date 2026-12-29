"""Inline queries ``status``, ``sessions``, ``screen``, ``keys``, ``role``, ``links``, ``ask``, ``voice`` — agents' status and terminal.

Inert until the bot owner enables inline mode in @BotFather (/setinline):
Telegram sends no inline queries before that. Shapes:

- ``status <chat_id>:<thread_id>`` — one topic's agent: an article ``status``
  (the readable card) and an article ``status.v1.json`` (the JSON a client such
  as a custom Telegram app reads without sending anything). The ids are a
  hint, never authorization: an inline query carries no chat, so the topic is
  looked up in the asking user's OWN bindings and its stored chat id must match.
- ``sessions <chat_id>`` — the state of every topic in that group the user
  has an agent bound in, plus the bot's machine name (``sessions.v1.json``),
  so a client learns which agents run without a ``status`` per topic.
- ``screen <chat_id>:<thread_id> [back=<N>]`` — that topic's terminal as text
  (pane_screen.py), for a client that draws it itself; same topic check.
- ``keys <chat_id>:<thread_id> <seq> <token>… .`` — press keys in that
  terminal and answer with its screen (inline_keys.py); same topic check.
- ``role <chat_id>:<thread_id>`` — that topic's /role text, for a client's
  role editor to start from; same topic check.
- ``links <chat_id>:<thread_id>`` — the links saved for that topic's project
  (project_links.py); ``links <chat_id>:<thread_id> del <id> .`` removes one.
  The topic must be the user's, but its agent needn't be running.
- ``ask <chat_id>:<thread_id>`` — the question the agent waits on, whole,
  for a client's answer sheet; same topic check. Kind ``widget`` (its
  AskUserQuestion, answered with ``/answer``, handlers/ask_answer.py) or
  ``text`` (a poll it wrote, answered by a message, handlers/poll_buttons.py).
- ``voice <chat_id>:<thread_id> up <id> <i>/<n> <data>`` — one piece of a
  phone's voice-call offer; ``voice <chat_id>:<thread_id> <id>`` — how that
  call started: pending, the answer SDP or an error (handlers/voice_call.py);
  only for the user who sent the offer.
- anything else (``@bot``, ``@bot status``, ``@bot <name>``) — one card per
  agent of the user, filtered by name, for official Telegram.

Only ``ALLOWED_USERS`` get results; everyone else gets an empty answer, cached
per user (``is_personal``: a shared cache would hand that emptiness to the
owner too). ``status`` and ``sessions`` answers come from caches, never from
tmux; ``screen`` captures the pane (read-only, a few ms); ``keys`` is the only
one that types.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextvars import ContextVar

from telegram import (
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import Application, CommandHandler, ContextTypes

from ..agent_status import (
    MAX_JSON_CHARS,
    MORE_MODELS_RESULT,
    AgentStatus,
    agent_state,
    last_error_of,
    build_status,
    pending_ask,
)
from ..ask_state import ask_json
from ..config import config
from ..i18n import tr
from ..pane_screen import MAX_BACK, MAX_PARTS, screen_messages
from ..project_links import links_messages, store as link_store
from ..session import TOPIC_ROLE_MAX_CHARS, session_manager
from . import effective_user, is_user_allowed, pane_cache
from .inline_keys import parse_keys_query, run_keys
from .poll_buttons import open_poll, poll_json, poll_pointer
from .voice_call import (
    answer_voice_piece,
    answer_voice_query,
    parse_voice_piece,
    parse_voice_target,
)

logger = logging.getLogger(__name__)

_TARGETED = re.compile(r"^\s*status\s+(-?\d+):(\d+)\s*$", re.IGNORECASE)
_ROLE = re.compile(r"^\s*role\s+(-?\d+):(\d+)\s*$", re.IGNORECASE)
_ASK = re.compile(r"^\s*ask\s+(-?\d+):(\d+)\s*$", re.IGNORECASE)
# The closing dot marks a finished query, as in `keys`.
_LINKS = re.compile(
    r"^\s*links\s+(-?\d+):(\d+)(?:\s+del\s+([0-9a-f]{1,16})\s+\.)?\s*$",
    re.IGNORECASE,
)
_SESSIONS = re.compile(r"^\s*sessions\s+(-?\d+)\s*$", re.IGNORECASE)
_SCREEN = re.compile(
    r"^\s*screen\s+(-?\d+):(\d+)((?:\s+(?:back=\d+|h=[0-9a-f]{6,40}))*)\s*$",
    re.IGNORECASE,
)
MAX_CARDS = 20
_STRANGER_CACHE_SEC = 3600
_SCREEN_RETRY_PARTS = 12
# A client polls `sessions` every ~30 s per group while its list is open.
SESSIONS_CACHE_SEC = 5
SLOW_ANSWER_SEC = 0.5


def parse_target(query: str) -> tuple[int, int] | None:
    """(chat_id, thread_id) from ``status <chat_id>:<thread_id>``, else None."""
    m = _TARGETED.match(query)
    return (int(m.group(1)), int(m.group(2))) if m else None


def parse_role_target(query: str) -> tuple[int, int] | None:
    """(chat_id, thread_id) from ``role <chat_id>:<thread_id>``, else None."""
    m = _ROLE.match(query)
    return (int(m.group(1)), int(m.group(2))) if m else None


async def _answer_role(
    query: InlineQuery, user_id: int, chat_id: int, thread_id: int
) -> None:
    """Answer ``role``: one ``role.v1.json`` article; [] for a foreign topic.

    The text is the user's own, so it stays out of the status JSON (which
    carries no message text) and comes only when a client asks for it.
    """
    if resolve_topic_binding(user_id, chat_id, thread_id) is None:
        await query.answer([], cache_time=0, is_personal=True)
        return
    payload = {
        "v": 1,
        "role": session_manager.get_topic_role(user_id, thread_id),
        "max": TOPIC_ROLE_MAX_CHARS,
    }
    await _answer(
        query,
        [
            InlineQueryResultArticle(
                id="role.v1.json",
                title="role.v1.json",
                input_message_content=InputTextMessageContent(
                    json.dumps(payload, ensure_ascii=False)
                ),
            )
        ],
        cache_time=0,
        is_personal=True,
    )


def parse_links_target(query: str) -> tuple[int, int, str] | None:
    """(chat_id, thread_id, id to delete or "") from ``links …``, else None."""
    m = _LINKS.match(query)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), (m.group(3) or "").lower()


async def _answer_links(
    query: InlineQuery, user_id: int, chat_id: int, thread_id: int, delete: str
) -> None:
    """Answer ``links``: ``links.v1.json`` and its parts; [] for a foreign topic.

    Not ``resolve_topic_binding``: the links outlive the agent's session. The
    chat id the bot stored for this user's topic is the same check without it.
    """
    project = None
    if session_manager.resolve_chat_id(user_id, thread_id) == chat_id:
        project = await session_manager.topic_project(user_id, thread_id)
    if project is None:
        await query.answer([], cache_time=0, is_personal=True)
        return
    if delete:
        link_store.drop(project.source, link_id=delete)
    messages = links_messages(project, link_store.links(project.source))
    await _answer(query, _articles(messages), cache_time=0, is_personal=True)


def parse_sessions_target(query: str) -> int | None:
    """chat_id from ``sessions <chat_id>``, else None."""
    m = _SESSIONS.match(query)
    return int(m.group(1)) if m else None


def sessions_json(user_id: int, chat_id: int) -> str:
    """``sessions.v1.json``: the state of each of the user's topics in that chat.

    Only the user's OWN bindings, like ``status``. Every bound topic is in it
    (``agent_state`` always has an answer): the client draws a missing topic
    as one without an agent, so a stalled poll must not drop any.
    """
    topics: dict[str, str] = {}
    errors: dict[str, str] = {}
    for uid, thread_id, binding in session_manager.iter_thread_bindings():
        if uid != user_id or session_manager.resolve_chat_id(uid, thread_id) != chat_id:
            continue
        state = agent_state(binding)
        topics[str(thread_id)] = state
        if state == "idle" and (kind := last_error_of(binding)):
            errors[str(thread_id)] = kind
    payload: dict = {
        "v": 1,
        "ts": int(time.time()),
        "host": config.host_name,
        "topics": topics,
    }
    if errors:
        payload["errors"] = errors
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


async def _answer_sessions(query: InlineQuery, user_id: int, chat_id: int) -> None:
    await _answer(
        query,
        [
            InlineQueryResultArticle(
                id="sessions.v1.json",
                title="sessions.v1.json",
                input_message_content=InputTextMessageContent(
                    sessions_json(user_id, chat_id)
                ),
            )
        ],
        cache_time=SESSIONS_CACHE_SEC,
        is_personal=True,
    )


def parse_ask_target(query: str) -> tuple[int, int] | None:
    """(chat_id, thread_id) from ``ask <chat_id>:<thread_id>``, else None."""
    m = _ASK.match(query)
    return (int(m.group(1)), int(m.group(2))) if m else None


async def _answer_ask(
    query: InlineQuery, user_id: int, chat_id: int, thread_id: int
) -> None:
    """Answer ``ask``: one ``ask.v1.json`` article; [] for a foreign topic.

    The question the agent waits on, whole, the moment its photo is in the
    topic — the status carries it too, shrunk when the status is full. From
    the poll's last capture, like status: the widget must be on screen.
    """
    found = resolve_topic_binding(user_id, chat_id, thread_id)
    if found is None:
        await query.answer([], cache_time=0, is_personal=True)
        return
    pending = pending_ask(found[1])
    poll = open_poll(user_id, thread_id) if pending is None else None
    payload: dict = {"v": 1, "ask": None}
    text = json.dumps(payload)
    if pending is not None or poll is not None:
        for level in range(3):
            if pending is not None:
                payload["ask"] = ask_json(*pending, level=level)
            elif poll is not None:
                payload["ask"] = poll_json(*poll, level=min(level, 1))
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            if len(text) <= MAX_JSON_CHARS:
                break
    await _answer(
        query,
        [
            InlineQueryResultArticle(
                id="ask.v1.json",
                title="ask.v1.json",
                input_message_content=InputTextMessageContent(text),
            )
        ],
        cache_time=0,
        is_personal=True,
    )


def parse_screen_target(query: str) -> tuple[int, int, int, str | None] | None:
    """(chat_id, thread_id, back, hash) from ``screen <chat>:<thread> [back=N] [h=…]``.

    ``back`` is clamped to ``MAX_BACK``; 0 means the visible screen only.
    ``hash`` is the ``hash`` of the screen the client shows: an unchanged
    visible screen is then answered with the meta alone.
    """
    m = _SCREEN.match(query)
    if not m:
        return None
    back, digest = 0, None
    for opt in m.group(3).split():
        key, _, value = opt.partition("=")
        if key.lower() == "back":
            back = min(int(value), MAX_BACK)
        else:
            digest = value.lower()
    return int(m.group(1)), int(m.group(2)), back, digest


def _reserved_commands(app: Application | None) -> set[str]:
    """Every slash command the bot handles itself (they never reach an agent)."""
    names: set[str] = set()
    if app is None:
        return names
    for group in app.handlers.values():
        for h in group:
            if isinstance(h, CommandHandler):
                names |= set(h.commands)
    return names


def resolve_topic_binding(
    user_id: int, chat_id: int, thread_id: int
) -> tuple[int, str] | None:
    """(user_id, binding) of the user's OWN agent in that topic, else None.

    No topic-owner fallback (unlike messages): an inline query carries no
    chat, so that would let one allowed user read another's agent in a group
    they aren't in. The same person's second account is covered by aliases.
    """
    binding = session_manager.get_window_for_thread(user_id, thread_id)
    if binding is None:
        return None
    if session_manager.resolve_chat_id(user_id, thread_id) != chat_id:
        return None
    return user_id, binding


def _card_article(rid: str, st: AgentStatus) -> InlineQueryResultArticle:
    return InlineQueryResultArticle(
        id=rid,
        title=f"{st.name} · {tr(f'astatus.state.{st.state}') if st.state else ''}".rstrip(
            " ·"
        ),
        description=st.summary() or None,
        input_message_content=InputTextMessageContent(st.card()),
    )


# Time the last answerInlineQuery call took, per handler task (contextvars
# keep concurrent queries apart), so a slow answer's log line says where the
# time went: the call to Telegram, or the bot's own work before it.
_answer_took: ContextVar[float] = ContextVar("inline_answer_took", default=0.0)


async def _answer(query: InlineQuery, results: list, **kw: object) -> None:
    t = time.perf_counter()
    try:
        await query.answer(results, **kw)  # type: ignore[arg-type]
    finally:
        _answer_took.set(time.perf_counter() - t)


def _note_slow(kind: str, t0: float) -> None:
    """Log a ``screen``/``keys`` answer that took the bot over SLOW_ANSWER_SEC.

    A client polls ``screen`` every second, so only the slow ones are worth a
    line, split into the answerInlineQuery call and everything before it. A
    delay in Telegram's delivery of the query itself the bot can't see.
    """
    took = time.perf_counter() - t0
    if took > SLOW_ANSWER_SEC:
        call = _answer_took.get()
        logger.info(
            "inline %s answered slowly: %.0f ms (answerInlineQuery %.0f ms, before it %.0f ms)",
            kind,
            took * 1000,
            call * 1000,
            (took - call) * 1000,
        )


def _articles(messages: list[tuple[str, str]]) -> list[InlineQueryResultArticle]:
    return [
        InlineQueryResultArticle(
            id=rid, title=rid, input_message_content=InputTextMessageContent(text)
        )
        for rid, text in messages
    ]


async def _answer_keys(
    query: InlineQuery,
    user_id: int,
    chat_id: int,
    thread_id: int,
    seq: int,
    raw_tokens: list[str],
) -> None:
    """Answer ``keys`` (inline_keys.py); [] for a foreign topic, nothing sent."""
    found = resolve_topic_binding(user_id, chat_id, thread_id)
    if found is None:
        await query.answer([], cache_time=0, is_personal=True)
        return
    screen, extra = await run_keys(
        user_id, chat_id, thread_id, found[1], seq, raw_tokens
    )
    messages = screen_messages(
        screen,
        ts=int(time.time()),
        panel=pane_cache.latest_panel(user_id, thread_id),
        extra=extra,
    )
    await _answer(query, _articles(messages), cache_time=0, is_personal=True)


async def _answer_screen(
    query: InlineQuery,
    user_id: int,
    chat_id: int,
    thread_id: int,
    back: int,
    digest: str | None = None,
) -> None:
    """Answer ``screen``: meta, then the text chunks; [] for a foreign topic.

    A long history makes a large answer (up to 49 × 4 KB). Should Telegram
    refuse one that big, the same capture goes again in fewer parts, the
    oldest history lines dropped, and the refusal is logged.
    """
    found = resolve_topic_binding(user_id, chat_id, thread_id)
    if found is None:
        await query.answer([], cache_time=0, is_personal=True)
        return
    screen = await session_manager.capture_screen(found[1], back=back)
    ts = int(time.time())
    panel = pane_cache.latest_panel(user_id, thread_id)
    if digest and not back and screen is not None and screen.digest() == digest:
        # The client already draws this capture: say so, send no parts.
        same = screen_messages(screen, ts=ts, panel=panel, same=True)
        await _answer(query, _articles(same), cache_time=0, is_personal=True)
        return

    async def results(max_parts: int) -> list[InlineQueryResultArticle]:
        if back:
            # A long history takes tens of ms to escape and cut: off the loop.
            messages = await asyncio.to_thread(
                screen_messages, screen, ts=ts, panel=panel, max_parts=max_parts
            )
        else:
            messages = screen_messages(screen, ts=ts, panel=panel, max_parts=max_parts)
        return _articles(messages)

    full = await results(MAX_PARTS)
    try:
        await _answer(query, full, cache_time=0, is_personal=True)
    except BadRequest as e:
        reason = str(e).lower()
        # Only a size refusal is worth a smaller retry; an expired query
        # would just fail again.
        if (
            len(full) <= _SCREEN_RETRY_PARTS + 1
            or "too old" in reason
            or ("query id is invalid" in reason)
        ):
            raise
        logger.warning(
            "inline screen: %d parts refused (%s); retrying with %d",
            len(full) - 1,
            e,
            _SCREEN_RETRY_PARTS,
        )
        await query.answer(
            await results(_SCREEN_RETRY_PARTS), cache_time=0, is_personal=True
        )


async def inline_status_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.inline_query
    if query is None:
        return
    user = effective_user(update)
    if user is None or not is_user_allowed(user.id):
        await query.answer([], cache_time=_STRANGER_CACHE_SEC, is_personal=True)
        return
    t0 = time.perf_counter()
    screen_target = parse_screen_target(query.query)
    if screen_target is not None:
        await _answer_screen(query, user.id, *screen_target)
        _note_slow("screen", t0)
        return
    role_target = parse_role_target(query.query)
    if role_target is not None:
        await _answer_role(query, user.id, *role_target)
        return
    links_target = parse_links_target(query.query)
    if links_target is not None:
        await _answer_links(query, user.id, *links_target)
        return
    ask_target = parse_ask_target(query.query)
    if ask_target is not None:
        await _answer_ask(query, user.id, *ask_target)
        _note_slow("ask", t0)
        return
    voice_piece = parse_voice_piece(query.query)
    if voice_piece is not None:
        await answer_voice_piece(query, user.id, *voice_piece, bot=context.bot)
        return
    voice_target = parse_voice_target(query.query)
    if voice_target is not None:
        await answer_voice_query(query, user.id, *voice_target)
        return
    sessions_chat = parse_sessions_target(query.query)
    if sessions_chat is not None:
        await _answer_sessions(query, user.id, sessions_chat)
        return
    keys_target = parse_keys_query(query.query)
    if keys_target is not None:
        await _answer_keys(query, user.id, *keys_target)
        _note_slow("keys", t0)
        return

    reserved = _reserved_commands(context.application)

    target = parse_target(query.query)
    results: list[InlineQueryResultArticle] = []
    if target is not None:
        found = resolve_topic_binding(user.id, *target)
        if found is not None:
            st = build_status(found[1], reserved)
            if st.ask is None:
                held = open_poll(found[0], target[1])
                if held is not None:
                    st.text_ask = poll_pointer(*held)
            results = [
                _card_article("status", st),
                InlineQueryResultArticle(
                    id="status.v1.json",
                    title="status.v1.json",
                    input_message_content=InputTextMessageContent(st.to_json()),
                ),
            ]
            more = st.more_models_json()
            if more is not None:
                results += _articles([(MORE_MODELS_RESULT, more)])
    else:
        needle = query.query.strip().lower()
        if needle == "status":
            needle = ""
        for uid, thread_id, binding in session_manager.iter_thread_bindings():
            if uid != user.id:
                continue
            name = session_manager.get_display_name(binding)
            if needle and needle not in name.lower():
                continue
            results.append(
                _card_article(f"status:{thread_id}", build_status(binding, reserved))
            )
            if len(results) >= MAX_CARDS:
                break
    await query.answer(results, cache_time=0, is_personal=True)
