"""Tests for turn_state — whether a turn runs, from hook and transcript events.

Event sequences mirror what Claude Code 2.1.353 fired in a live probe:
UserPromptSubmit → PreToolUse → PostToolUse → Stop; Esc → Interrupt (no
Stop); a refused permission → Interrupt reason permission_denied; a failed
request → StopFailure; /compact → PreCompact / PostCompact with no turn.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
import time

import pytest

from kikubot import hook, turn_state
from kikubot.turn_state import TurnTracker


def _row(ev: str, ts: float, pid: str | None = "p1", **extra) -> dict:
    row = {"ts": ts, "w": "@5", "sid": "s", "ev": ev, **extra}
    if pid is not None:
        row["pid"] = pid
    return row


@pytest.fixture
def tracker(tmp_path) -> TurnTracker:
    return TurnTracker(tmp_path / "agent_events.jsonl")


class TestTurnEvents:
    def test_a_turn_opens_and_closes(self, tracker):
        tracker.apply(_row("UserPromptSubmit", 100))
        tracker.apply(_row("PreToolUse", 101, tool="Bash", tuid="t1"))
        turn = tracker.turns["@5"]
        assert turn.is_open and turn.tool == ("Bash", "t1", 101)
        tracker.apply(_row("PostToolUse", 106, tool="Bash", tuid="t1"))
        assert turn.tool is None
        tracker.apply(_row("Stop", 108))
        assert not turn.is_open and turn.closed_by == "Stop"

    def test_a_late_tool_event_does_not_reopen_the_turn(self, tracker):
        # Async hooks: a PostToolUse can land after the turn's Stop.
        tracker.apply(_row("UserPromptSubmit", 100))
        tracker.apply(_row("Stop", 108))
        tracker.apply(_row("PreToolUse", 107.9, tool="Bash", tuid="t1"))
        tracker.apply(_row("PostToolUse", 108.1, tool="Bash", tuid="t1"))
        assert not tracker.turns["@5"].is_open
        tracker.apply(_row("UserPromptSubmit", 108.2))  # the same prompt, again
        assert not tracker.turns["@5"].is_open

    def test_an_end_of_an_older_turn_leaves_the_new_one_open(self, tracker):
        tracker.apply(_row("UserPromptSubmit", 100, pid="p1"))
        tracker.apply(_row("UserPromptSubmit", 120, pid="p2"))
        tracker.apply(_row("Stop", 119, pid="p1"))
        assert tracker.turns["@5"].open_id == "p2"

    @pytest.mark.parametrize("why", ["stop", "permission_denied"])
    def test_an_interrupt_closes_it(self, tracker, why):
        tracker.apply(_row("UserPromptSubmit", 100))
        tracker.apply(_row("PermissionRequest", 101, tool="Bash"))
        assert tracker.turns["@5"].asking_since == 101
        tracker.apply(_row("Interrupt", 103, src="user", why=why))
        turn = tracker.turns["@5"]
        assert not turn.is_open and turn.asking_since is None

    def test_a_failure_closes_it_and_is_kept(self, tracker):
        tracker.apply(_row("UserPromptSubmit", 100))
        tracker.apply(_row("StopFailure", 101, err="rate_limit"))
        turn = tracker.turns["@5"]
        assert not turn.is_open and turn.failure == ("rate_limit", 101)
        tracker.apply(_row("UserPromptSubmit", 200, pid="p2"))
        assert turn.failure is None  # a new turn forgets it

    def test_compaction_counts_as_busy(self, tracker):
        tracker.apply(_row("PreCompact", 100, trig="manual"))
        assert tracker.still_open("@5", screen_shows_end=False, now=110)
        tracker.apply(_row("PostCompact", 112, trig="manual"))
        assert not tracker.still_open("@5", screen_shows_end=False, now=113)

    def test_a_failed_compaction_does_not_stay_busy(self, tracker):
        # Probed: PreCompact, then StopFailure — and no PostCompact ever.
        tracker.apply(_row("PreCompact", 100, pid="c1", trig="manual"))
        tracker.apply(_row("StopFailure", 107, pid="c1", err="invalid_request"))
        assert not tracker.still_open("@5", screen_shows_end=False, now=110)
        assert tracker.turns["@5"].failure == ("invalid_request", 107)

    def test_idle_prompt_closes_a_turn_whose_end_was_missed(self, tracker):
        tracker.apply(_row("UserPromptSubmit", 100))
        tracker.apply(_row("Notification", 200, nt="idle_prompt"))
        assert not tracker.turns["@5"].is_open

    def test_a_transcripts_turn_events(self, tracker):
        # Codex's rollout: task_started / task_complete by turn_id.
        tracker.note_session_turn("@9", "open", "turn-a")
        assert tracker.turns["@9"].is_open
        tracker.note_session_turn("@9", "close", "turn-b")  # not this turn
        assert tracker.turns["@9"].is_open
        tracker.note_session_turn("@9", "close", "turn-a")
        assert not tracker.turns["@9"].is_open


class TestStillOpen:
    def test_unknown_window_is_not_open(self, tracker):
        assert tracker.still_open("@5", screen_shows_end=False) is False

    def test_open_while_the_screen_is_unreadable(self, tracker):
        # A form the parser doesn't know yet: the events still say busy.
        tracker.apply(_row("UserPromptSubmit", 100))
        assert tracker.still_open("@5", screen_shows_end=False, now=400)

    def test_the_screens_end_closes_it_after_a_grace(self, tracker):
        tracker.apply(_row("UserPromptSubmit", 100))
        # Right after the prompt the old done marker is still on screen.
        assert tracker.still_open("@5", screen_shows_end=True, now=102)
        assert not tracker.still_open("@5", screen_shows_end=True, now=110)
        assert tracker.turns["@5"].closed_by == "screen"

    def test_a_turn_with_no_events_for_long_closes(self, tracker):
        tracker.apply(_row("UserPromptSubmit", 100))
        late = 100 + turn_state.OPEN_TURN_MAX_SEC + 1
        assert not tracker.still_open("@5", screen_shows_end=False, now=late)


class TestReadingTheFile:
    def test_appended_lines_are_read_once_and_a_partial_one_waits(self, tmp_path):
        path = tmp_path / "agent_events.jsonl"
        tr = TurnTracker(path)
        with path.open("w") as fh:
            fh.write(json.dumps(_row("UserPromptSubmit", 100)) + "\n")
            fh.write('{"ts": 101, "w": "@5", "ev": "St')  # mid-write
        tr.refresh(force=True)
        assert tr.turns["@5"].is_open
        with path.open("a") as fh:
            fh.write('op", "pid": "p1"}\n')
        tr.refresh(force=True)
        assert not tr.turns["@5"].is_open

    def test_a_big_file_is_rotated_without_losing_lines(self, tmp_path, monkeypatch):
        monkeypatch.setattr(turn_state, "_ROTATE_BYTES", 10)
        path = tmp_path / "agent_events.jsonl"
        tr = TurnTracker(path)
        path.write_text(json.dumps(_row("UserPromptSubmit", 100)) + "\n")
        tr.refresh(force=True)
        assert not path.exists() and (tmp_path / "agent_events.jsonl.1").exists()
        path.write_text(json.dumps(_row("Stop", 101)) + "\n")
        tr.refresh(force=True)
        assert not tr.turns["@5"].is_open


class TestHookWriter:
    def _run(self, monkeypatch, tmp_path, payload, tmux_out="kikubot:@7\n"):
        monkeypatch.setenv("KIKUBOT_DIR", str(tmp_path))
        monkeypatch.setenv("TMUX_PANE", "%7")
        monkeypatch.setenv("TMUX_SESSION_NAME", "kikubot")
        monkeypatch.setattr(sys, "argv", ["kikubot", "hook", "--turn"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=tmux_out),
        )
        hook.hook_main()
        path = tmp_path / hook.TURN_EVENTS_FILE
        return (
            [json.loads(x) for x in path.read_text().splitlines()]
            if path.exists()
            else []
        )

    _PAYLOAD = {
        "session_id": "0f0e0d0c-0b0a-4908-8706-050403020100",
        "hook_event_name": "PreToolUse",
        "prompt_id": "5fdae9a2-9943-441d-8572-7a936c920d03",
        "tool_name": "Bash",
        "tool_use_id": "toolu_01",
        "tool_input": {"command": "cat secrets.txt"},
    }

    def test_records_the_small_fields_only(self, monkeypatch, tmp_path):
        (row,) = self._run(monkeypatch, tmp_path, self._PAYLOAD)
        assert row["w"] == "@7" and row["ev"] == "PreToolUse"
        assert row["pid"] == self._PAYLOAD["prompt_id"] and row["tool"] == "Bash"
        assert "secrets" not in json.dumps(row)  # tool input never stored

    def test_a_pane_outside_the_bots_tmux_records_nothing(self, monkeypatch, tmp_path):
        assert self._run(monkeypatch, tmp_path, self._PAYLOAD, "mine:@1\n") == []

    def test_turn_hooks_are_async_and_marked(self):
        hooks = hook.turn_hooks("/venv/bin/kikubot hook")
        assert set(hooks) == set(hook.TURN_EVENTS)
        (group,) = hooks["Stop"]
        assert group["hooks"][0] == {
            "type": "command",
            "command": "/venv/bin/kikubot hook --turn",
            "async": True,
        }


class TestBusyCheckFallsBackToTheTurn:
    """SessionManager.is_agent_working: the screen first, then the events."""

    _UNKNOWN_FORM = "\n".join(
        ["✻ Some form a new release draws", "─" * 40, "  ❯ ", "─" * 40, "  footer"]
    )
    _DONE = "\n".join(["✻ Cooked for 12s", "─" * 40, "  ❯ ", "─" * 40, "  footer"])

    def _mgr(self):
        from kikubot.session import SessionManager, WindowState

        mgr = SessionManager.__new__(SessionManager)
        mgr.window_states = {"@5": WindowState(session_id="", cwd="", window_name="")}
        return mgr

    def test_an_open_turn_keeps_an_unreadable_screen_busy(self):
        mgr = self._mgr()
        assert mgr.is_agent_working("@5", self._UNKNOWN_FORM) is False
        turn_state.tracker().apply(_row("UserPromptSubmit", time.time()))
        assert mgr.is_agent_working("@5", self._UNKNOWN_FORM) is True

    def test_the_done_marker_wins_once_the_events_go_quiet(self):
        mgr = self._mgr()
        turn_state.tracker().apply(_row("UserPromptSubmit", time.time() - 60))
        assert mgr.is_agent_working("@5", self._DONE) is False


class TestScreenCanary:
    def test_an_unknown_status_line_is_kept_and_reported_once(self):
        from kikubot import screen_canary
        from kikubot.terminal_parser import is_claude_working

        pane = "\n".join(["✻ Some form a new release draws (12)", "─" * 40, "  ❯ "])
        assert is_claude_working(pane) is False
        assert is_claude_working(pane.replace("12", "13")) is False  # same shape
        (entry,) = screen_canary.take_unsent(now=1000)
        assert entry["kind"] == "status" and "new release" in entry["sample"]
        assert screen_canary.take_unsent(now=1001) == []

    def test_a_held_mismatch_is_kept(self):
        from kikubot import screen_canary

        mgr = TestBusyCheckFallsBackToTheTurn()._mgr()
        turn_state.tracker().apply(_row("UserPromptSubmit", time.time()))
        pane = "\n".join(["  some output", "─" * 40, "  ❯ ", "─" * 40, "  footer"])
        assert mgr.is_agent_working("@5", pane) is True
        assert screen_canary.take_unsent() == []  # not held long enough yet
        screen_canary._mismatch_since["@5"] -= screen_canary.MISMATCH_HOLD_SEC + 1
        assert mgr.is_agent_working("@5", pane) is True
        (entry,) = screen_canary.take_unsent()
        assert entry["kind"] == "mismatch" and "some output" in entry["sample"]

    def test_the_daily_cap(self):
        from kikubot import screen_canary

        for i in range(screen_canary.MAX_REPORTS_PER_DAY + 2):
            screen_canary.note("status", "claude", f"form {'x' * i}")
        assert (
            len(screen_canary.take_unsent(now=5000))
            == screen_canary.MAX_REPORTS_PER_DAY
        )
        assert screen_canary.take_unsent(now=5001) == []
        assert len(screen_canary.take_unsent(now=5000 + 86401)) == 2
