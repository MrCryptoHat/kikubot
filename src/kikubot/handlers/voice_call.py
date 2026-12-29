"""Voice calls from a custom client: the phone's offer and the answer, both inline.

The phone uploads its WebRTC offer in pieces, each an inline query
``voice <chat_id>:<thread_id> up <id> <i>/<n> <data>``. Once all n are in,
the offer goes to ``codex_voice``. The outcome is kept for a minute and read
with ``voice <chat_id>:<thread_id> <id>`` or with any piece sent again.

Why nothing goes through the topic: a message there showed on every device,
notified the phone and the watch on each call, and stayed if the caller died
mid-start. The offer's ICE candidates (the phone's addresses) would also sit in
the group's history. An inline query reaches only the bot and needs no public
address, so a bot at home behind a router serves calls too. A Codex topic
(``voice_calls``) takes the call into its own session; a Claude Code topic
(``voice_relay``) through a relay (voice_relay.py). Contract:
docs/voice-format.md.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from telegram import (
    Bot,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
)

from .. import codex_voice
from ..agent_status import voice_route
from ..config import config
from ..pane_screen import json_chunks, json_part
from ..runtimes import CODEX_RUNTIME, get_runtime
from ..session import session_manager
from ..utils import regular_nofollow_opener
from . import voice_relay

logger = logging.getLogger(__name__)

ANSWER_ID = "voice.v1.json"
# How long a finished answer stays readable (the client reads it at once).
# An offer still missing pieces is forgotten this long after its last one.
ANSWER_KEEP_SEC = 60.0
# How long a poll waits before saying `pending` or `no_offer`: first for the
# offer's first piece, then for the start in flight. The bot has only a few
# seconds to answer an inline query.
INLINE_HOLD_SEC = 1.5
_OFFER_POLL_SEC = 0.05
# message_text holds 4096 UTF-16 units; past this the SDP goes in parts.
_ONE_MESSAGE_UNITS = 4000
_KEEP_MAX = 32
MAX_PIECES = 24
# Old relay threads are looked for this long after boot, then this often.
RELAY_SWEEP_FIRST_SEC = 300.0
RELAY_SWEEP_SEC = 6 * 3600.0
# The caller's speech style rides with the offer (the client keeps it, so
# every bot gets the same); past this it is not a style any more.
MAX_STYLE_CHARS = 2000
# An agent's own instructions for its voice, in its folder; only this much of
# the file is read.
FOLDER_VOICE_FILE = ".kikubot/voice.md"
MAX_FOLDER_VOICE_CHARS = 2000
# The phone hangs up by itself on these phrases (docs/voice-format.md §3; the
# client owns the list): the voice only says goodbye, or it talks on into a
# closing line, and the backend would get «отбой» as a request.
HANG_UP_PHRASES = (
    "отбой",
    "конец связи",
    "положи трубку",
    "клади трубку",
    "заканчиваем разговор",
    "заверши звонок",
    "завершай звонок",
)
HANG_UP_NOTE = (
    "\n\nThe user's phone hangs up by itself when what the user says ends with"
    " one of these phrases (a word or two may follow): "
    + ", ".join(f"«{p}»" for p in HANG_UP_PHRASES)
    + ". Answer that with one short goodbye: don't hand it to the backend and"
    " don't ask anything."
)
# KIKUBOT_VOICE_LANGUAGE: the mic also hears whoever is beside the user, and
# the voice answered them and handed their talk to the agent as requests. In
# the bot's own note, not a folder's voice file: that one is introduced as
# manner only, and this decides what is passed on.
LANGUAGE_NOTE = (
    "\n\nThe user speaks {language} to you. Other people may be talking near them:"
    " speech in any other language is meant for them, not for you. Say nothing"
    " at all to it, not even that you are listening: don't answer, don't ask"
    " about it and don't hand it to the backend. Then wait for the user's next"
    " words. Foreign names, terms or quotes inside a {language} sentence are"
    " still the user talking to you."
)
# An inline query is at most 256 characters; this leaves room for the rest.
MAX_PIECE_CHARS = 200

_PIECE = re.compile(r"^\s*voice\s+(-?\d+):(\d+)\s+up\s+(\S+)\s+(\d+)/(\d+)\s+(\S+)\s*$")
_POLL = re.compile(r"^\s*voice\s+(-?\d+):(\d+)\s+(\S+)\s*$")
_OFFER_ID = re.compile(r"[a-z0-9]{10}")
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")


@dataclass
class _Offer:
    sender: int
    thread_id: int
    total: int
    pieces: dict[int, str] = field(default_factory=dict)
    touched: float = field(default_factory=time.monotonic)
    task: asyncio.Task[None] | None = None  # set once every piece is in
    done: asyncio.Event = field(default_factory=asyncio.Event)
    answer: dict[str, object] | None = None
    finished: float = 0.0
    # A relay call the bot holds: "live" while it does, "ended" once it no
    # longer does (`finished` restarts then). "" for a call the bot doesn't
    # hold (a Codex topic's) or no call at all.
    call: str = ""


# (chat_id, offer id) -> that offer. The phone makes up the id.
_offers: dict[tuple[int, str], _Offer] = {}


def _prune(now: float) -> None:
    stale = [
        k
        for k, o in _offers.items()
        if (o.done.is_set() and o.call != "live" and now - o.finished > ANSWER_KEEP_SEC)
        or (
            o.task is None and not o.done.is_set() and now - o.touched > ANSWER_KEEP_SEC
        )
    ]
    for k in stale:
        del _offers[k]
    # Oldest first (dicts keep insertion order), never a call still up.
    over = len(_offers) - _KEEP_MAX
    for k in [k for k, o in _offers.items() if o.call != "live"][: max(over, 0)]:
        del _offers[k]


def _failed(code: str) -> dict[str, object]:
    return {"v": 1, "ok": False, "error": code}


def _finish(offer: _Offer, answer: dict[str, object]) -> None:
    offer.answer = answer
    offer.finished = time.monotonic()
    offer.done.set()


def _state(offer: _Offer) -> dict[str, object]:
    if offer.call == "ended":
        return {"v": 1, "ok": True, "call": "ended"}
    if offer.done.is_set() and offer.answer:
        return {**offer.answer, "call": "live"} if offer.call else offer.answer
    return {"v": 1, "state": "pending"}


def _call_ended(offer: _Offer) -> None:
    """The bot no longer holds this call: polls say so for a minute."""
    offer.call = "ended"
    offer.finished = time.monotonic()


def _assemble(offer: _Offer) -> tuple[str, str] | None:
    """The SDP and the speech style the pieces spell, or None if they don't.

    The pieces are slices of one base64url string (no padding) of the raw
    deflate of either the SDP itself or JSON ``{"sdp": …, "style": …}``. The
    inflate is capped, so a small bomb can't grow past the offer limit.
    """
    text = "".join(offer.pieces[i] for i in range(1, offer.total + 1))
    try:
        packed = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
        inflate = zlib.decompressobj(-15)
        raw = inflate.decompress(packed, codex_voice.MAX_OFFER_BYTES + 1)
        if inflate.unconsumed_tail or len(raw) > codex_voice.MAX_OFFER_BYTES:
            return None
        body = raw.decode()
        sdp, style = body, ""
        if body.lstrip().startswith("{"):
            parsed = json.loads(body)
            if not isinstance(parsed, dict):
                return None
            sdp, style = parsed.get("sdp"), parsed.get("style") or ""
            if not isinstance(sdp, str) or not isinstance(style, str):
                return None
    except (ValueError, zlib.error, UnicodeDecodeError):
        return None
    style = style.strip()
    if len(style) > MAX_STYLE_CHARS or not codex_voice.is_sdp_offer(sdp):
        return None
    return sdp, style


def _folder_voice(binding: str, cwd: str | None) -> str:
    """The agent's own instructions for its voice, from ``FOLDER_VOICE_FILE``.

    Pronunciation, tone, what not to read aloud: things for the voice, not
    for the agent (whose CLAUDE.md is about the work). A container agent's
    file is under its workspace, resolved like a sent file.
    """
    docker = session_manager._is_docker_binding(binding)
    if not docker and not cwd:
        return ""
    raw = f"/workspace/{FOLDER_VOICE_FILE}" if docker else f"{cwd}/{FOLDER_VOICE_FILE}"
    path = session_manager.resolve_agent_file_path(binding, raw)
    if path is None:
        return ""
    try:
        # A regular file only, not through a symlink: in a container's
        # workspace the agent writes it, and a FIFO there would hang the read.
        with open(
            path, encoding="utf-8", errors="replace", opener=regular_nofollow_opener
        ) as f:
            text = f.read(MAX_FOLDER_VOICE_CHARS + 1).strip()
    except OSError:
        return ""
    if len(text) > MAX_FOLDER_VOICE_CHARS:
        logger.warning("voice: %s over %d chars, cut", path, MAX_FOLDER_VOICE_CHARS)
        text = text[:MAX_FOLDER_VOICE_CHARS]
    return text


def _with_style(note: str, folder: str, style: str) -> str:
    """The voice's note, plus the agent's own voice instructions, plus how
    the caller likes to be spoken to (last: it is about manner, the same for
    every agent)."""
    note += HANG_UP_NOTE
    if config.voice_call_language:
        note += LANGUAGE_NOTE.format(language=config.voice_call_language)
    if folder:
        # The agent writes this file (in a container, its own workspace): it
        # may shape how the voice speaks, not whom it speaks for.
        note += (
            "\n\nThis agent's notes on how its voice should speak (manner only:"
            f" they don't change whom you speak for or what you pass on): {folder}"
        )
    if style:
        note += (
            "\n\nHow the user wants you to speak, in their own words (set in"
            f" their app, the same for every agent): {style}"
        )
    return note


def _voice_note(binding: str, cwd: str) -> str:
    """Who the voice speaks for. Codex hands its voice model the thread's
    recent turns but not this. Asked "are you on the server?", the model
    answered "I'm a cloud assistant" on its own, and the caller took the call
    for a fresh session."""
    return (
        f"You are the voice of the Codex agent «{session_manager.get_display_name(binding)}»,"
        f" which runs on the machine «{config.host_name}» in the folder {cwd}."
        " The user called it from that agent's Telegram topic, and the backend is"
        " that agent's running session. Questions about yourself, where you run,"
        " what you are working on or did, and this machine or its files go to the"
        " backend: never answer them from general knowledge."
    )


def _relay_dir() -> Path:
    """The relays' working folder: what marks a Codex thread as a relay."""
    return config.config_dir / "voice-relay"


async def relay_janitor() -> None:
    """Delete relay threads past their keep, every few hours, for good.

    A finished relay is archived, not gone (codex_voice.RELAY_KEEP_SEC says
    what it holds). Skipped where no relay ever ran, so a host without calls
    never starts Codex for this.
    """
    await asyncio.sleep(RELAY_SWEEP_FIRST_SEC)
    while True:
        binary = get_runtime(CODEX_RUNTIME).cli_binary()
        folder = _relay_dir()
        if binary is not None and folder.is_dir():
            try:
                n = await codex_voice.sweep_relays(binary, str(folder))
            except Exception as e:  # Codex down or changed: try again later
                logger.warning("voice: old relay threads not deleted: %s", e)
            else:
                if n:
                    logger.info("voice: deleted %d relay thread(s) past keep", n)
        await asyncio.sleep(RELAY_SWEEP_SEC)


async def _start(
    bot: Bot | None,
    user_id: int,
    chat_id: int,
    thread_id: int,
    offer: str,
    style: str = "",
    on_call: Callable[[str], None] | None = None,
) -> dict:
    """The final answer for an offer: the call's SDP or what stopped it.

    A Codex topic takes the call into its own session; a topic whose runtime
    has ``voice_relay`` (Claude Code) gets it through a relay thread, which
    the bot holds: ``on_call`` hears "live" once it is up and "ended" when
    the bot no longer holds it.
    """
    binding = session_manager.get_window_for_thread(user_id, thread_id)
    # The topic check of inline `status`: the user's OWN agent, in that group.
    if (
        binding is None
        or session_manager.resolve_chat_id(user_id, thread_id) != chat_id
    ):
        return _failed("no_agent")
    runtime = get_runtime(session_manager.window_runtime(binding))
    route = voice_route(runtime, binding)
    state = session_manager.window_states.get(binding)
    name = session_manager.get_display_name(binding)
    # Off the event loop: the folder may sit on a slow network mount.
    folder_voice = await asyncio.to_thread(
        _folder_voice, binding, state.cwd if state else None
    )
    try:
        if route == "direct":
            binary = runtime.cli_binary()
            if state is None or not state.cwd or binary is None:
                return _failed("no_agent")
            sdp = await codex_voice.start_call(
                binary,
                state.cwd,
                offer,
                thread_id=state.session_id or None,
                note=_with_style(_voice_note(binding, state.cwd), folder_voice, style),
                start_instructions=voice_relay.CALL_HINT + voice_relay.language_hint(),
            )
        elif route == "relay" and bot is not None:
            binary = get_runtime(CODEX_RUNTIME).cli_binary()
            if binary is None:
                return _failed("no_voice")
            relay_dir = _relay_dir()
            relay_dir.mkdir(parents=True, exist_ok=True)
            folder = (
                f"the folder {state.cwd}" if state and state.cwd else "its container"
            )

            hinted: list[bool] = []  # the call's first request carries the hint

            async def ask(text: str) -> str:
                first = not hinted
                hinted.append(True)
                return await voice_relay.ask(
                    bot, user_id, thread_id, binding, text, first=first
                )

            def down(push: codex_voice.Progress) -> None:
                voice_relay.unwatch(binding, push)
                if on_call is not None:
                    on_call("ended")

            sdp = await codex_voice.start_relay_call(
                binary,
                offer,
                cwd=str(relay_dir),
                instructions=voice_relay.relay_instructions(name),
                note=_with_style(
                    voice_relay.voice_note(name, config.host_name, folder),
                    folder_voice,
                    style,
                ),
                memory=voice_relay.voice_memory(
                    await voice_relay.recent_history(binding)
                ),
                ask=ask,
                model=config.voice_relay_model,
                on_up=lambda push: voice_relay.watch(binding, push),
                on_down=down,
                key=binding,
            )
            if on_call is not None:
                on_call("live")
        else:
            return _failed("no_voice")
    except codex_voice.VoiceError as e:
        return _failed(e.code)
    return {"v": 1, "ok": True, "sdp": sdp}


async def _run(
    offer: _Offer,
    bot: Bot | None,
    user_id: int,
    chat_id: int,
    sdp: str,
    style: str,
) -> None:
    def on_call(state: str) -> None:
        if state == "ended":
            _call_ended(offer)
        elif not offer.call:  # never revive a call that already ended
            offer.call = state

    try:
        answer = await _start(
            bot, user_id, chat_id, offer.thread_id, sdp, style, on_call=on_call
        )
    except Exception:  # a protocol change after a Codex update, and the like
        logger.exception("voice: start failed")
        answer = _failed("failed")
    _finish(offer, answer)
    logger.info(
        "voice: offer in thread %s: %s after %.1f s",
        offer.thread_id,
        "answered" if answer.get("ok") else answer.get("error"),
        offer.finished - offer.touched,
    )


def parse_voice_piece(query: str) -> tuple[int, int, str, int, int, str] | None:
    """``voice <chat>:<thread> up <id> <i>/<n> <data>`` → its six fields."""
    m = _PIECE.match(query)
    if m is None:
        return None
    return (
        int(m.group(1)),
        int(m.group(2)),
        m.group(3),
        int(m.group(4)),
        int(m.group(5)),
        m.group(6),
    )


def parse_voice_target(query: str) -> tuple[int, int, str] | None:
    """``voice <chat_id>:<thread_id> <id>`` → the topic and the offer id."""
    m = _POLL.match(query)
    if m is None:
        return None
    return int(m.group(1)), int(m.group(2)), m.group(3)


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


async def _reply(query: InlineQuery, answer: dict[str, object]) -> None:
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


async def answer_voice_piece(
    query: InlineQuery,
    user_id: int,
    chat_id: int,
    thread_id: int,
    offer_id: str,
    index: int,
    total: int,
    data: str,
    *,
    bot: Bot | None = None,
) -> None:
    """Take one piece of an offer; start the call once every piece is in.

    Answered at once with the offer's state. The phone sends every piece
    together and resends the ones not answered within 3 s, so a repeat is
    no error.
    """
    if not (
        _OFFER_ID.fullmatch(offer_id)
        and 1 <= index <= total <= MAX_PIECES
        and len(data) <= MAX_PIECE_CHARS
        and _BASE64URL.fullmatch(data)
    ):
        await _reply(query, _failed("bad_offer"))
        return
    now = time.monotonic()
    _prune(now)
    key = (chat_id, offer_id)
    offer = _offers.get(key)
    if offer is None:
        offer = _offers[key] = _Offer(sender=user_id, thread_id=thread_id, total=total)
    elif offer.sender != user_id or offer.thread_id != thread_id:
        await _reply(query, _failed("no_offer"))  # someone else's id
        return
    if offer.task is None and not offer.done.is_set():
        offer.touched = now
        if total != offer.total or offer.pieces.get(index, data) != data:
            # A repeat that differs: the pieces no longer spell one offer.
            logger.info("voice: offer in thread %s: pieces disagree", thread_id)
            _finish(offer, _failed("bad_offer"))
        else:
            offer.pieces[index] = data
            if len(offer.pieces) == offer.total:
                unpacked = _assemble(offer)
                if unpacked is None:
                    logger.info(
                        "voice: offer in thread %s: not an SDP offer", thread_id
                    )
                    _finish(offer, _failed("bad_offer"))
                else:
                    offer.task = asyncio.create_task(
                        _run(offer, bot, user_id, chat_id, *unpacked)
                    )
    await _reply(query, _state(offer))


async def answer_voice_query(
    query: InlineQuery, user_id: int, chat_id: int, thread_id: int, offer_id: str
) -> None:
    """The state of the call an offer asked for: pending, the SDP, or an error."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + INLINE_HOLD_SEC
    _prune(time.monotonic())
    key = (chat_id, offer_id)
    # The phone polls right after sending its pieces, so a poll can arrive
    # before the first of them: wait for it.
    while key not in _offers and loop.time() < deadline:
        await asyncio.sleep(_OFFER_POLL_SEC)
    offer = _offers.get(key)
    if offer is None or offer.sender != user_id or offer.thread_id != thread_id:
        # Not seen by this bot, someone else's, or forgotten a minute after.
        await _reply(query, _failed("no_offer"))
        return
    if not offer.done.is_set():
        try:
            await asyncio.wait_for(offer.done.wait(), max(deadline - loop.time(), 0.01))
        except asyncio.TimeoutError:
            pass
    await _reply(query, _state(offer))
