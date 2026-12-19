"""Voice calls from a custom client: the phone's offer in a topic, the answer inline.

A document named ``voice-offer.sdp`` in a topic is not material for the agent
but a request to talk to it by voice. The offer goes to ``codex_voice``; the
outcome is kept for a minute and read with the inline query
``voice <chat_id>:<thread_id> <offer message_id>``.

Why the two halves differ: an offer (1-6 KB) can't ride an inline query (256
chars), so it comes as a message; an answer posted back into the topic would
notify the phone and the watch on every call, mark the topic unread and stay
in every other client if the caller died mid-start, so it goes inline. Both
need no public address, so a bot at home behind a router serves calls too.
Only a runtime with ``voice_calls`` (Codex) takes them. Contract:
docs/voice-format.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field

from telegram import (
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    Message,
    Update,
)
from telegram.error import TelegramError
from telegram.ext import ContextTypes, filters

from .. import codex_voice
from ..config import config
from ..pane_screen import json_chunks, json_part
from ..runtimes import get_runtime
from ..session import session_manager
from . import effective_user, get_thread_id, is_user_allowed

logger = logging.getLogger(__name__)

VOICE_OFFER_NAME = "voice-offer.sdp"
ANSWER_ID = "voice.v1.json"
# A finished answer stays readable this long; the client reads it at once.
ANSWER_KEEP_SEC = 60.0
# How long one inline query waits for a start in flight before saying
# `pending`: the bot has only a few seconds to answer an inline query.
INLINE_HOLD_SEC = 1.5
_OFFER_POLL_SEC = 0.05
# message_text holds 4096 UTF-16 units; past this the SDP goes in parts.
_ONE_MESSAGE_UNITS = 4000
_KEEP_MAX = 32

_VOICE = re.compile(r"^\s*voice\s+(-?\d+):(\d+)\s+(\d+)\s*$", re.IGNORECASE)


class _VoiceOffer(filters.MessageFilter):
    def filter(self, message: Message) -> bool:
        doc = message.document
        return doc is not None and doc.file_name == VOICE_OFFER_NAME


VOICE_OFFER = _VoiceOffer(name="VoiceOffer")


@dataclass
class _Offer:
    sender: int
    thread_id: int | None
    received: float = field(default_factory=time.monotonic)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    answer: dict[str, object] | None = None
    finished: float = 0.0


# (chat_id, offer message_id) -> its call start. Message ids are per chat.
_offers: dict[tuple[int, int], _Offer] = {}


def _prune(now: float) -> None:
    stale = [
        k
        for k, o in _offers.items()
        if o.done.is_set() and now - o.finished > ANSWER_KEEP_SEC
    ]
    for k in stale:
        del _offers[k]
    while len(_offers) > _KEEP_MAX:  # oldest first; dicts keep insertion order
        del _offers[next(iter(_offers))]


def _failed(code: str) -> dict[str, object]:
    return {"v": 1, "ok": False, "error": code}


async def _start(user_id: int, thread_id: int | None, message: Message) -> dict:
    """The final answer for an offer: the call's SDP or what stopped it."""
    wid = (
        session_manager.get_window_for_thread(user_id, thread_id)
        if thread_id is not None
        else None
    )
    if wid is None:
        return _failed("no_agent")
    runtime = get_runtime(session_manager.window_runtime(wid))
    if session_manager._is_docker_binding(wid) or not runtime.voice_calls:
        return _failed("no_voice")
    state = session_manager.window_states.get(wid)
    binary = runtime.cli_binary()
    if state is None or not state.cwd or binary is None:
        return _failed("no_agent")

    doc = message.document
    if doc is None or (doc.file_size or 0) > codex_voice.MAX_OFFER_BYTES:
        return _failed("bad_offer")
    try:
        raw = bytes(await (await doc.get_file()).download_as_bytearray())
    except TelegramError as e:
        logger.warning("voice: offer download failed: %s", e)
        return _failed("failed")
    try:
        offer = raw.decode()
    except UnicodeDecodeError:
        return _failed("bad_offer")
    if len(raw) > codex_voice.MAX_OFFER_BYTES or not codex_voice.is_sdp_offer(offer):
        return _failed("bad_offer")

    try:
        sdp = await codex_voice.start_call(
            binary, state.cwd, offer, thread_id=state.session_id or None
        )
    except codex_voice.VoiceError as e:
        return _failed(e.code)
    except Exception:  # a protocol change after a Codex update, and the like
        logger.exception("voice: start failed")
        return _failed("failed")
    return {"v": 1, "ok": True, "sdp": sdp}


async def voice_offer_handler(
    update: Update, _context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Start the call an offer asks for; nothing is posted to the chat."""
    message = update.message
    user = effective_user(update)
    if message is None or user is None or not is_user_allowed(user.id):
        return  # a stranger's file: no call, no record
    raw_sender = update.effective_user
    sender = config.canonical_user_id(raw_sender.id if raw_sender else user.id)
    thread_id = get_thread_id(update)
    # Recorded before the first await: the client asks right after sending.
    now = time.monotonic()
    _prune(now)
    offer = _Offer(sender=sender, thread_id=thread_id)
    _offers[(message.chat_id, message.message_id)] = offer
    try:
        offer.answer = await _start(user.id, thread_id, message)
    finally:
        if offer.answer is None:
            offer.answer = _failed("failed")
        offer.finished = time.monotonic()
        offer.done.set()
    logger.info(
        "voice: offer %s in thread %s: %s after %.1f s",
        message.message_id,
        thread_id,
        "answered" if offer.answer.get("ok") else offer.answer.get("error"),
        offer.finished - offer.received,
    )


def parse_voice_target(query: str) -> tuple[int, int, int] | None:
    """``voice <chat_id>:<thread_id> <message_id>`` → the three ids."""
    m = _VOICE.match(query)
    if m is None:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def voice_messages(answer: dict[str, object]) -> list[tuple[str, str]]:
    """``(article id, text)`` for an answer; an SDP too long for one message
    goes in ``{"d": …}`` parts after the meta, as ``screen`` does."""
    text = json.dumps(answer, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-16-le")) // 2 <= _ONE_MESSAGE_UNITS:
        return [(ANSWER_ID, text)]
    parts = json_chunks(str(answer["sdp"]))
    meta = {k: v for k, v in answer.items() if k != "sdp"}
    meta["parts"] = len(parts)
    out = [(ANSWER_ID, json.dumps(meta, separators=(",", ":")))]
    out += [(f"voice.{i}", json_part(p)) for i, p in enumerate(parts, 1)]
    return out


async def answer_voice_query(
    query: InlineQuery, user_id: int, chat_id: int, thread_id: int, message_id: int
) -> None:
    """The state of the call an offer asked for: pending, the SDP, or an error."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + INLINE_HOLD_SEC
    _prune(time.monotonic())
    key = (chat_id, message_id)
    # The client learns the offer's id the moment Telegram accepts it, so its
    # first query can arrive before the offer message does: wait for it.
    while key not in _offers and loop.time() < deadline:
        await asyncio.sleep(_OFFER_POLL_SEC)
    offer = _offers.get(key)
    if offer is None or offer.sender != user_id or offer.thread_id != thread_id:
        # Not seen by this bot, someone else's, or forgotten a minute after.
        answer: dict[str, object] = _failed("no_offer")
    else:
        if not offer.done.is_set():
            try:
                await asyncio.wait_for(
                    offer.done.wait(), max(deadline - loop.time(), 0.01)
                )
            except asyncio.TimeoutError:
                pass
        answer = offer.answer if offer.done.is_set() and offer.answer else {}
        if not answer:
            answer = {"v": 1, "state": "pending"}
    await query.answer(
        [
            InlineQueryResultArticle(
                id=rid, title=rid, input_message_content=InputTextMessageContent(text)
            )
            for rid, text in voice_messages(answer)
        ],
        cache_time=0,
        is_personal=True,
    )
