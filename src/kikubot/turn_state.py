"""Whether each agent's turn is open, from events instead of the screen.

The pane shows what an agent draws, and every release can draw a busy turn
some new way (a «*» spinner frame, an API-retry line): read alone, each one
became an agent «idle» mid-turn. This keeps a second signal that doesn't
care how the screen looks:

- Claude windows the bot starts fire async hooks (hook.TURN_EVENTS) that
  append to ``agent_events.jsonl``: UserPromptSubmit opens a turn, and Stop,
  StopFailure, Interrupt or SessionEnd close it. Each event carries the
  turn's prompt_id, so a late async PostToolUse can't reopen a closed turn.
  A window started before this existed fires nothing until it restarts.
- Codex writes ``task_started`` / ``task_complete`` into its rollout; the
  monitor hands them over (``note_session_turn``).

``SessionManager.is_agent_working`` asks the screen first and this second,
leaning toward busy. A turn open here is closed by its end event, or once
the screen positively shows the turn over (``AgentRuntime.shows_turn_end``)
for ``SCREEN_END_GRACE_SEC``, or after ``OPEN_TURN_MAX_SEC`` with no event
while the screen isn't busy, so a missed end event can't pin an agent busy.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

SCREEN_END_GRACE_SEC = 5.0
OPEN_TURN_MAX_SEC = 30 * 60
_REFRESH_SEC = 0.5
_ROTATE_BYTES = 512 * 1024

_OPENERS = frozenset({"UserPromptSubmit"})
_CLOSERS = frozenset({"Stop", "StopFailure", "Interrupt", "SessionEnd"})


@dataclass
class Turn:
    """One window's turn as the events tell it."""

    open_id: str | None = None  # the open turn's prompt/turn id; None = closed
    opened_at: float = 0.0
    last_at: float = 0.0  # newest event of any kind
    tool: tuple[str, str, float] | None = None  # (name, tool_use_id, since)
    asking_since: float | None = None  # a permission dialog is up
    compacting_since: float | None = None
    failure: tuple[str, float] | None = None  # StopFailure's error, when
    closed_by: str = ""
    closed_id: str | None = None  # the last turn closed: never reopened

    @property
    def is_open(self) -> bool:
        return self.open_id is not None

    def close(self, why: str, at: float) -> None:
        self.closed_id, self.open_id = self.open_id, None
        self.tool = None
        self.asking_since = None
        self.closed_by = why
        self.last_at = max(self.last_at, at)


class TurnTracker:
    """Tails ``agent_events.jsonl`` and keeps a ``Turn`` per binding."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._offset = 0
        self._inode: int | None = None
        self._partial = b""
        self._read_at = 0.0
        self.turns: dict[str, Turn] = {}

    # --- reading ------------------------------------------------------------

    def refresh(self, *, force: bool = False) -> None:
        """Apply events appended since the last read (cheap: one stat)."""
        now = time.monotonic()
        if not force and now - self._read_at < _REFRESH_SEC:
            return
        self._read_at = now
        try:
            st = self._path.stat()
        except OSError:
            return
        if st.st_ino != self._inode or st.st_size < self._offset:
            self._inode, self._offset, self._partial = st.st_ino, 0, b""
        if st.st_size > self._offset:
            self._read_from(self._path)
        if self._offset >= _ROTATE_BYTES and self._offset >= st.st_size:
            self._rotate()

    def _read_from(self, path: Path) -> None:
        from .utils import regular_opener

        try:
            with open(path, "rb", opener=regular_opener) as fh:
                fh.seek(self._offset)
                data = fh.read()
        except OSError:
            return
        self._offset += len(data)
        data = self._partial + data
        lines = data.split(b"\n")
        self._partial = lines.pop()
        for raw in lines:
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if isinstance(row, dict):
                self.apply(row)

    def _rotate(self) -> None:
        """Move the file aside; a line a hook adds meanwhile is still read."""
        old = self._path.with_name(self._path.name + ".1")
        try:
            os.replace(self._path, old)
        except OSError:
            return
        self._read_from(old)
        self._inode, self._offset, self._partial = None, 0, b""

    # --- events -------------------------------------------------------------

    def apply(self, row: dict) -> None:
        """Fold one hook record into its window's turn."""
        window, event = row.get("w"), row.get("ev")
        if not isinstance(window, str) or not isinstance(event, str):
            return
        try:
            ts = float(row.get("ts") or 0.0)
        except (TypeError, ValueError):
            return
        pid = row.get("pid") if isinstance(row.get("pid"), str) else None
        turn = self.turns.setdefault(window, Turn())
        turn.last_at = max(turn.last_at, ts)
        current = turn.is_open and (pid is None or pid == turn.open_id)
        if event in _OPENERS or event in _CLOSERS or row.get("nt") == "idle_prompt":
            # A compaction that fails ends in StopFailure with no PostCompact
            # (probed): any turn boundary means it isn't running any more.
            turn.compacting_since = None
        if event in _OPENERS:
            if ts >= turn.opened_at and (pid is None or pid != turn.closed_id):
                turn.open_id, turn.opened_at = pid or f"t{ts}", ts
                turn.tool = turn.asking_since = None
                turn.failure, turn.closed_by = None, ""
        elif event in _CLOSERS:
            if current or event == "SessionEnd":
                turn.close(event, ts)
            if event == "StopFailure" and (current or not turn.is_open):
                turn.failure = (str(row.get("err") or "unknown"), ts)
        elif event == "PreToolUse" and current:
            turn.tool = (str(row.get("tool") or ""), str(row.get("tuid") or ""), ts)
            turn.asking_since = None
        elif event in ("PostToolUse", "PostToolUseFailure") and current:
            if turn.tool and turn.tool[1] == str(row.get("tuid") or ""):
                turn.tool = None
            turn.asking_since = None
        elif event == "PermissionRequest" and current:
            turn.asking_since = ts
        elif event == "PreCompact":
            turn.compacting_since = ts
        elif event == "PostCompact":
            turn.compacting_since = None
        elif event == "Notification" and row.get("nt") == "idle_prompt":
            # ~60 s after the agent finished: whatever end we missed, it's over
            if turn.is_open and ts - turn.opened_at > 60:
                turn.close("idle_prompt", ts)

    def note_session_turn(self, binding: str, kind: str, turn_id: str) -> None:
        """A turn event a runtime's transcript carries (Codex's rollout)."""
        now = time.time()
        turn = self.turns.setdefault(binding, Turn())
        turn.last_at = now
        if kind == "open":
            turn.open_id, turn.opened_at = turn_id or f"t{now}", now
            turn.tool = turn.asking_since = None
            turn.failure, turn.closed_by = None, ""
        elif kind == "close" and turn.is_open and turn_id in ("", turn.open_id):
            turn.close("transcript", now)

    # --- questions ----------------------------------------------------------

    def turn(self, binding: str) -> Turn | None:
        self.refresh()
        return self.turns.get(binding)

    def still_open(
        self, binding: str, *, screen_shows_end: bool, now: float | None = None
    ) -> bool:
        """Whether the turn is open, for a screen that doesn't look busy.

        Closes it on the screen's own evidence that the turn ended (held for
        ``SCREEN_END_GRACE_SEC``, so a turn whose spinner hasn't been drawn
        yet stays open), and after ``OPEN_TURN_MAX_SEC`` without events.
        """
        turn = self.turn(binding)
        if turn is None:
            return False
        now = time.time() if now is None else now
        if turn.compacting_since and now - turn.compacting_since < OPEN_TURN_MAX_SEC:
            return True  # compaction runs without a turn of its own
        if not turn.is_open:
            return False
        quiet = now - turn.last_at
        if screen_shows_end and quiet > SCREEN_END_GRACE_SEC:
            logger.info("Turn of %s closed by its screen (no end event)", binding)
            turn.close("screen", now)
            return False
        if quiet > OPEN_TURN_MAX_SEC:
            logger.info("Turn of %s closed: no event for %.0f s", binding, quiet)
            turn.close("timeout", now)
            return False
        return True

    def forget(self, binding: str) -> None:
        self.turns.pop(binding, None)


_tracker: TurnTracker | None = None


def tracker() -> TurnTracker:
    """The bot's tracker over ``<config dir>/agent_events.jsonl``."""
    global _tracker
    if _tracker is None:
        from .config import config
        from .hook import TURN_EVENTS_FILE

        _tracker = TurnTracker(config.config_dir / TURN_EVENTS_FILE)
    return _tracker
