"""Screens the bot can't read yet: kept, and reported once each.

A new agent release shows up in two ways before anyone notices:

- a status line the parser doesn't know (``terminal_parser`` calls
  ``note("status", …)``): busy-detection may be wrong while it shows;
- a screen that doesn't read busy for ``MISMATCH_HOLD_SEC`` while the turn
  events say a turn runs (``SessionManager.is_agent_working`` calls
  ``note_mismatch``): the bot leans to busy then, but the screen form is
  new to it.

Each distinct shape (digits folded) lands in ``unknown_screens.json`` with a
sample, and ``take_unsent`` hands the poll loop the ones nobody was told
about yet, at most ``MAX_REPORTS_PER_DAY``. Fixing one: teach the parser the
form, add a test from the sample, delete its entry.
"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path

logger = logging.getLogger(__name__)

MISMATCH_HOLD_SEC = 5.0
MAX_REPORTS_PER_DAY = 5
_MAX_ENTRIES = 200
_SAMPLE_CHARS = 300

_entries: dict[str, dict] | None = None
_mismatch_since: dict[str, float] = {}
_reported: list[float] = []


def _path() -> Path:
    from .config import config

    return config.config_dir / "unknown_screens.json"


def _load() -> dict[str, dict]:
    global _entries
    if _entries is None:
        try:
            data = json.loads(_path().read_text(encoding="utf-8"))
            _entries = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _entries = {}
    return _entries


def _save() -> None:
    from .utils import atomic_write_json

    try:
        atomic_write_json(_path(), _load())
    except OSError as e:
        logger.debug("Cannot write %s: %s", _path(), e)


def _shape(text: str) -> str:
    """A sample's identity: digits folded, spacing squashed, cut short."""
    text = re.sub(r"\d+(?:[.,]\d+)?", "N", text)
    return " ".join(text.split())[:120]


def note(kind: str, runtime: str, sample: str) -> None:
    """Keep one unknown screen shape (``kind``: status | mismatch)."""
    sample = sample.strip()[:_SAMPLE_CHARS]
    if not sample:
        return
    key = f"{kind}:{runtime}:{_shape(sample)}"
    entries = _load()
    now = time.time()
    entry = entries.get(key)
    if entry is not None:
        entry["count"] = int(entry.get("count", 0)) + 1
        entry["last"] = now
        return  # counted in memory; saved with the next new shape
    if len(entries) >= _MAX_ENTRIES:
        return
    entries[key] = {
        "kind": kind,
        "runtime": runtime,
        "sample": sample,
        "first": now,
        "last": now,
        "count": 1,
        "reported": False,
    }
    logger.warning("Unknown %s screen (%s): %r", runtime, kind, sample[:120])
    _save()


def note_mismatch(
    binding: str, runtime: str, sample: str, now: float | None = None
) -> None:
    """The screen didn't read busy during an open turn; kept once it holds."""
    now = time.monotonic() if now is None else now
    since = _mismatch_since.setdefault(binding, now)
    if now - since >= MISMATCH_HOLD_SEC:
        note("mismatch", runtime, sample)


def clear_mismatch(binding: str) -> None:
    """The screen reads busy (or the turn ended): no mismatch running."""
    _mismatch_since.pop(binding, None)


def take_unsent(now: float | None = None) -> list[dict]:
    """New shapes nobody was told about, marked told, within the daily cap."""
    now = time.time() if now is None else now
    _reported[:] = [t for t in _reported if now - t < 86400]
    out: list[dict] = []
    for entry in _load().values():
        if entry.get("reported") or len(_reported) >= MAX_REPORTS_PER_DAY:
            continue
        entry["reported"] = True
        _reported.append(now)
        out.append(dict(entry))
    if out:
        _save()
    return out
