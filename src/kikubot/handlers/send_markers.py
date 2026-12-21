"""The agent's attachment markers: ``(send file: …)`` and ``(send photo: …)``.

kikubot's own protocol, taught to every session by ``hook._AGENT_BRIEF``: a
marker in the agent's reply text uploads that file to the topic, and the
marker is stripped from the text. ``send file`` delivers the file itself as a
document (uncompressed, original name); ``send photo`` shows an image in the
chat as a picture (Telegram recompresses it). The agent picks per task.

Every path goes through ``session_manager.resolve_agent_file_path`` — the
docker ``/workspace`` whitelist is the security perimeter, whichever marker.
A marker that can't be honoured is never silent: a rejected or missing path
gets an in-topic notice, and a photo Telegram won't take (wrong type, over
10 MB, odd dimensions) goes out as a document instead. Consecutive photo
markers go out as one album (up to ten per album).

A marker inside backticks or a code block is quoted, not given: an agent
explaining the protocol writes `` `(send file: …)` `` and must not trigger an
upload or a «nothing at that path» notice. Such a marker stays in the text.

Key function: ``deliver_markers(bot, chat_id, wid, text, **send_kwargs)`` →
the text with its markers removed.
"""

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

from telegram import Bot

from .. import i18n
from ..session import session_manager
from ..utils import regular_opener
from .message_sender import safe_send, send_document, send_photo

logger = logging.getLogger(__name__)

MARKER_RE = re.compile(r"\(send (file|photo): ([^)]+)\)")
# A fence line: up to three spaces, then three or more backticks or tildes.
_FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})")
# An inline code span on one line: a backtick run closed by a run of the same
# length (CommonMark's rule, without spans across lines).
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)[^\n]*?(?<!`)\1(?!`)")

# What Telegram's sendPhoto takes: JPEG/PNG/WebP up to 10 MB. Anything else
# under a photo marker is sent as a document rather than refused.
PHOTO_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".webp"})
PHOTO_MAX_BYTES = 10 * 1024 * 1024
ALBUM_MAX = 10


def _code_ranges(text: str) -> list[tuple[int, int]]:
    """``[start, end)`` spans of fenced blocks and inline code in ``text``.

    An unclosed fence runs to the end, as Markdown renders it.
    """
    ranges: list[tuple[int, int]] = []
    fence: tuple[str, int, int] | None = None  # (char, length, start)
    pos = 0
    for line in text.splitlines(keepends=True):
        m = _FENCE_RE.match(line)
        if fence is None:
            if m:
                fence = (m.group(1)[0], len(m.group(1)), pos)
        elif (
            m
            and m.group(1)[0] == fence[0]
            and len(m.group(1)) >= fence[1]
            and not line[m.end() :].strip()
        ):
            ranges.append((fence[2], pos + len(line)))
            fence = None
        pos += len(line)
    if fence is not None:
        ranges.append((fence[2], len(text)))
    fences = list(ranges)
    for m in _INLINE_CODE_RE.finditer(text):
        if not any(a <= m.start() < b for a, b in fences):
            ranges.append((m.start(), m.end()))
    return ranges


def _live_markers(text: str) -> list[re.Match[str]]:
    """The markers to act on: every one outside code."""
    code = _code_ranges(text)
    return [
        m
        for m in MARKER_RE.finditer(text)
        if not any(a <= m.start() < b for a, b in code)
    ]


def has_markers(text: str) -> bool:
    return bool(_live_markers(text))


def strip_markers(text: str) -> str:
    """``text`` without its live markers (and the whitespace after each)."""
    out: list[str] = []
    pos = 0
    for m in _live_markers(text):
        out.append(text[pos : m.start()])
        pos = m.end()
        while pos < len(text) and text[pos].isspace():
            pos += 1
    out.append(text[pos:])
    return "".join(out).strip()


def _photo_ok(path: Path) -> bool:
    try:
        size = path.stat().st_size
    except OSError:
        return False
    return path.suffix.lower() in PHOTO_SUFFIXES and 0 < size <= PHOTO_MAX_BYTES


def _read_bytes(path: Path) -> bytes:
    # The agent writes these files: a FIFO planted under a photo marker must
    # not hang the read.
    with open(path, "rb", opener=regular_opener) as f:
        return f.read(PHOTO_MAX_BYTES + 1)


async def _send_photos(
    bot: Bot, chat_id: int, paths: list[Path], **send_kwargs: Any
) -> None:
    """One album per ``ALBUM_MAX`` photos; a batch Telegram refuses goes as documents."""
    for start in range(0, len(paths), ALBUM_MAX):
        batch = paths[start : start + ALBUM_MAX]
        try:
            images = [("photo", await asyncio.to_thread(_read_bytes, p)) for p in batch]
        except OSError as e:
            logger.warning("send-photo read failed (%s): falling back to documents", e)
            images = []
        if images and await send_photo(bot, chat_id, images, **send_kwargs):
            continue
        # Refused by Telegram, or the network stayed down through send_photo's
        # retries: the file still reaches the topic.
        logger.info(
            "send-photo failed for %d file(s): sending as documents", len(batch)
        )
        for path in batch:
            await send_document(bot, chat_id, str(path), **send_kwargs)


async def deliver_markers(
    bot: Bot, chat_id: int, wid: str, text: str, **send_kwargs: Any
) -> str:
    """Upload every marker's file in ``text``, in order; return the text without them."""
    pending_photos: list[Path] = []

    async def flush_photos() -> None:
        if pending_photos:
            await _send_photos(bot, chat_id, list(pending_photos), **send_kwargs)
            pending_photos.clear()

    for marker in _live_markers(text):
        kind, raw = marker.group(1), marker.group(2).strip()
        resolved = session_manager.resolve_agent_file_path(wid, raw)
        if resolved is None:
            logger.warning(
                "send-%s rejected (binding=%s, path=%r) — "
                "outside /workspace whitelist or unknown agent",
                kind,
                wid,
                raw,
            )
            await flush_photos()
            await safe_send(
                bot, chat_id, i18n.tr("bot.send_file_rejected", path=raw), **send_kwargs
            )
            continue
        if not resolved.is_file():
            logger.warning(
                "send-%s missing (binding=%s, path=%r, resolved=%s)",
                kind,
                wid,
                raw,
                resolved,
            )
            await flush_photos()
            await safe_send(
                bot, chat_id, i18n.tr("bot.send_file_missing", path=raw), **send_kwargs
            )
            continue
        if kind == "photo" and _photo_ok(resolved):
            pending_photos.append(resolved)
            continue
        if kind == "photo":
            logger.info(
                "send-photo of %s isn't a photo Telegram takes: as a document", resolved
            )
        await flush_photos()
        await send_document(bot, chat_id, str(resolved), **send_kwargs)
    await flush_photos()
    return strip_markers(text)
