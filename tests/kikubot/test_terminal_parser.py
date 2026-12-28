"""Tests for terminal_parser — regex-based detection of Claude Code UI elements."""

import pytest

from kikubot.terminal_parser import (
    background_commands,
    claude_screen_activity,
    claude_turn_ended,
    codex_turn_ended,
    composer_holds_text,
    detect_model_switch,
    extract_bash_output,
    extract_interactive_content,
    has_codex_queued_messages,
    is_claude_working,
    is_codex_working,
    is_interactive_ui,
    is_tui_ready,
    parse_login_code,
    parse_login_url,
    parse_status_line,
    strip_pane_chrome,
)


# ── is_claude_working ────────────────────────────────────────────────────

_SEP = "────────────────────────────────────────"


def _pane(
    *above_separator: str,
    transcript: str = "",
    footer: str = "  [Opus 4.7] Context: 41%",
) -> str:
    """Build a pane: optional transcript, then <lines> directly above the
    chrome separator, then the input box and the footer under it."""
    parts: list[str] = []
    if transcript:
        parts += [transcript, ""]
    parts += list(above_separator)
    parts += [_SEP, "  ❯ ", _SEP, footer]
    return "\n".join(parts) + "\n"


class TestIsClaudeWorking:
    def test_active_turn_interrupt_hint(self):
        # Admin test (ii): active spinner line with the interrupt hint.
        pane = _pane("✶ Orbiting… (3m 13s · ↓ 13.9k tokens · esc to interrupt)")
        assert is_claude_working(pane) is True

    def test_active_turn_live_counter_no_hint(self):
        # Admin test (iii): extended-thinking turn — shows the running
        # counter "(3m 13s · …" but not "esc to interrupt". Still active.
        pane = _pane("✶ Orbiting… (3m 13s · ↓ tokens · thought for 34s)")
        assert is_claude_working(pane) is True

    def test_completed_turn_marker_with_hint_in_transcript_is_not_working(self):
        # Admin test (i) — the regression this fix exists for: "esc to
        # interrupt" appears in the transcript (we're discussing the
        # feature), but the line above the separator is the done marker.
        pane = _pane(
            "✻ Cooked for 12s",
            transcript="...discussing how to detect 'esc to interrupt' in the pane...",
        )
        assert "esc to interrupt" in pane  # it really is in there
        assert is_claude_working(pane) is False

    @pytest.mark.parametrize(
        "marker",
        [
            "Cooked for 12s",
            "Brewed for 2m 33s",
            "Cogitated for 2m 49s",
            "Sautéed for 53s",
        ],
    )
    def test_done_markers_not_working(self, marker: str):
        # Admin test (iv) + variants.
        assert is_claude_working(_pane(f"✻ {marker}")) is False

    def test_interrupt_hint_only_in_transcript_no_status_line(self):
        # "esc to interrupt" deep in the transcript, plain prompt below —
        # the old blind .search() over the whole pane read this as busy.
        pane = _pane(transcript="The marker is the literal string 'esc to interrupt'.")
        assert "esc to interrupt" in pane
        assert is_claude_working(pane) is False

    def test_case_insensitive(self):
        assert is_claude_working(_pane("✶ Working… (3s · ESC TO INTERRUPT)")) is True

    @pytest.mark.parametrize(
        "status",
        [
            # «*» is one of the spinner's frames
            "* Onioning… (1m 0s · ↓ 104 tokens)",
            # a turn's first second, before the counter
            "✢ Coalescing…",
            "✻ Mulling… (running UserPromptSubmit hooks… 1/2 · 3s)",
            "✻ Compacting conversation… (8s)",
            # API trouble: the agent says so itself, for minutes at a time
            "✻ Waiting for API response · will retry in 4m 7s · check your network",
            "✻ 529 Overloaded · retrying in 5s · attempt 5/10",
            "✻ 500 Internal server error · retrying in 15s · attempt 7/10",
            "✻ API error · retrying in 22s · attempt 2/10",
            "✻ Connection refused — a firewall or proxy may be blocking it"
            " (ECONNREFUSED) · retrying in 3s · attempt 1/10",
        ],
    )
    def test_live_forms_without_a_counter(self, status: str):
        # Each one read as idle before (Claude Code 2.1.353, captured live).
        assert is_claude_working(_pane(status)) is True

    def test_done_with_a_background_shell_is_not_working(self):
        pane = _pane(
            "✻ Cooked for 5s · done 11:34 PM · 1 shell still running",
            footer="  ⏵⏵ auto mode on · 1 shell · ↓ to manage",
        )
        assert is_claude_working(pane) is False

    def test_the_footer_says_busy(self):
        # No status line to read (a frame between two renders), but the
        # footer under the input box carries the hint.
        pane = _pane(footer="  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt")
        assert is_claude_working(pane) is True

    def test_the_hint_in_the_input_box_is_not_the_footer(self):
        # Typed into the input box, above the box's bottom border.
        pane = "\n".join(
            [
                "✻ Cooked for 5s",
                _SEP,
                "  ❯ how does esc to interrupt work",
                _SEP,
                "  ⏵⏵ auto mode on",
            ]
        )
        assert is_claude_working(pane) is False

    def test_empty_pane_not_working(self):
        assert is_claude_working("") is False
        assert is_claude_working("   \n  \n") is False

    def test_plain_prompt_not_working(self):
        assert is_claude_working(_pane()) is False

    def test_no_chrome_separator_not_working(self):
        assert is_claude_working("just some\noutput\nno chrome\n") is False


# ── parse_status_line ────────────────────────────────────────────────────


class TestRatingRow:
    """Claude Code's rating row sits between the status line and the input
    box (reported by the screen canary, 2026-12-24)."""

    ROW = "  1: Bad    2: Fine   3: Good   0: Dismiss\n"
    BOX = "─" * 60 + "\n❯ \n" + "─" * 60 + "\n  ⏵⏵ auto mode on\n"

    @pytest.mark.parametrize("head", ["", "● How is Claude doing this session?\n"])
    def test_a_working_agent_still_reads_busy(self, head: str):
        pane = "✽ Julienning… (6s · ↓ 503 tokens)\n\n" + head + self.ROW + self.BOX
        assert is_claude_working(pane)

    def test_a_finished_turn_still_reads_finished(self):
        pane = "✻ Sautéed for 32s · done 2:38 AM\n\n" + self.ROW + self.BOX
        assert not is_claude_working(pane)
        assert claude_turn_ended(pane)
        note = "  ⎿  Interrupted · What should Claude do instead?\n"
        assert claude_turn_ended(note + self.ROW + self.BOX)


class TestParseStatusLine:
    @pytest.mark.parametrize(
        ("spinner", "rest", "expected"),
        [
            ("·", "Working on task", "Working on task"),
            ("✻", "  Reading file  ", "Reading file"),
            ("✽", "Thinking deeply", "Thinking deeply"),
            ("✶", "Analyzing code", "Analyzing code"),
            ("✳", "Processing input", "Processing input"),
            ("✢", "Building project", "Building project"),
            ("*", " Onioning…", "Onioning…"),
        ],
    )
    def test_spinner_chars(self, spinner: str, rest: str, expected: str, chrome: str):
        pane = f"some output\n{spinner}{rest}\n{chrome}"
        assert parse_status_line(pane) == expected

    @pytest.mark.parametrize(
        "pane",
        [
            pytest.param("just normal text\nno spinners here\n", id="no_spinner"),
            pytest.param("", id="empty"),
        ],
    )
    def test_returns_none(self, pane: str):
        assert parse_status_line(pane) is None

    def test_no_chrome_returns_none(self):
        """Without chrome separator, status can't be determined."""
        pane = "output\n✻ Doing work\nno chrome here\n"
        assert parse_status_line(pane) is None

    def test_blank_line_between_status_and_chrome(self, chrome: str):
        """Status line with blank lines before separator."""
        pane = f"output\n✻ Doing work\n\n{chrome}"
        assert parse_status_line(pane) == "Doing work"

    def test_idle_no_status(self, chrome: str):
        """Idle pane (no status line above chrome) returns None."""
        pane = f"some output\n● Tool result\n{chrome}"
        assert parse_status_line(pane) is None

    def test_markdown_asterisk_is_not_a_spinner(self, chrome: str):
        """«*» is a spinner frame only with a space after it."""
        pane = f"some output\n*emphasis*\n{chrome}"
        assert parse_status_line(pane) is None

    def test_false_positive_bullet(self, chrome: str):
        """· in regular output must NOT be detected as status."""
        pane = f"· bullet point one\n· bullet point two\nsome result\n{chrome}"
        assert parse_status_line(pane) is None

    def test_uses_fixture(self, sample_pane_status_line: str):
        assert parse_status_line(sample_pane_status_line) == "Reading file src/main.py"


# ── extract_interactive_content ──────────────────────────────────────────


class TestExtractInteractiveContent:
    def test_exit_plan_mode(self, sample_pane_exit_plan: str):
        result = extract_interactive_content(sample_pane_exit_plan)
        assert result is not None
        assert result.name == "ExitPlanMode"
        assert "Would you like to proceed?" in result.content
        assert "ctrl-g to edit in" in result.content

    def test_exit_plan_mode_variant(self):
        pane = (
            "  Claude has written up a plan\n  ─────\n  Details here\n  Esc to cancel\n"
        )
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "ExitPlanMode"
        assert "Claude has written up a plan" in result.content

    def test_exit_plan_mode_v213x_render(self):
        """v2.1.3x: `ctrl+g` (plus, not dash) in the footer. The drift used to
        demote this widget to the generic PermissionPrompt match — plan-text
        surfacing keys on the ExitPlanMode name, so the name must survive."""
        pane = (
            "   Claude has written up a plan and is ready to execute. Would you like to\n"
            "   proceed?\n"
            "\n"
            "   ❯ 1. Yes, and use auto mode\n"
            "     2. Yes, manually approve edits\n"
            "     3. No, refine with Ultraplan on Claude Code on the web\n"
            "     4. Tell Claude what to change\n"
            "\n"
            "   ctrl+g to edit in Vim  ·\n"
            "                         ~/.claude/plans/plan-a-tiny-refactor.md\n"
        )
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "ExitPlanMode"
        assert "ctrl+g to edit in" in result.content

    def test_ask_user_multi_tab(self, sample_pane_ask_user_multi_tab: str):
        result = extract_interactive_content(sample_pane_ask_user_multi_tab)
        assert result is not None
        assert result.name == "AskUserQuestion"
        assert "←" in result.content

    def test_ask_user_single_tab(self, sample_pane_ask_user_single_tab: str):
        result = extract_interactive_content(sample_pane_ask_user_single_tab)
        assert result is not None
        assert result.name == "AskUserQuestion"
        assert "Enter to select" in result.content

    def test_ask_user_numbered_ascii(self, sample_pane_ask_user_numbered_ascii: str):
        # Claude Code reworked AskUserQuestion to numbered ASCII checkboxes
        # (`  1. [ ] …`, `❯ 2. [ ] …`); the unicode-only patterns missed it,
        # so docker bindings stopped getting the photo+nav notification.
        result = extract_interactive_content(sample_pane_ask_user_numbered_ascii)
        assert result is not None
        assert result.name == "AskUserQuestion"
        assert "Enter to select" in result.content
        assert "[ ] Option A" in result.content

    def test_permission_prompt(self, sample_pane_permission: str):
        result = extract_interactive_content(sample_pane_permission)
        assert result is not None
        assert result.name == "PermissionPrompt"
        assert "Do you want to proceed?" in result.content

    def test_restore_checkpoint(self):
        pane = (
            "  Restore the code to a previous state?\n"
            "  ─────\n"
            "  Some details\n"
            "  Enter to continue\n"
        )
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "RestoreCheckpoint"
        assert "Restore the code" in result.content

    def test_settings(self):
        pane = "  Settings: press tab to cycle\n  ─────\n  Option 1\n  Esc to cancel\n"
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "Settings"
        assert "Settings:" in result.content

    def test_settings_model_picker(self, sample_pane_settings: str):
        result = extract_interactive_content(sample_pane_settings)
        assert result is not None
        assert result.name == "Settings"
        assert "Select model" in result.content
        assert "Sonnet" in result.content
        assert "Enter to confirm" in result.content

    def test_settings_esc_to_cancel_bottom(self):
        pane = (
            "  Settings: press tab to cycle\n"
            "  ─────\n"
            "  Model\n"
            "  ─────\n"
            "  ● claude-sonnet-4-20250514\n"
            "  ○ claude-opus-4-20250514\n"
            "  Esc to cancel\n"
        )
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "Settings"
        assert "Esc to cancel" in result.content

    def test_settings_esc_to_exit_bottom(self):
        pane = (
            "  Settings: press tab to cycle\n"
            "  ─────\n"
            "  Model\n"
            "  ─────\n"
            "  ● Default (Opus 4.6)\n"
            "  ○ claude-sonnet-4-20250514\n"
            "\n"
            "  Enter to confirm · Esc to exit\n"
        )
        result = extract_interactive_content(pane)
        assert result is not None
        assert result.name == "Settings"
        assert "Enter to confirm" in result.content

    @pytest.mark.parametrize(
        "pane",
        [
            pytest.param("$ echo hello\nhello\n$\n", id="no_ui"),
            pytest.param("", id="empty"),
        ],
    )
    def test_returns_none(self, pane: str):
        assert extract_interactive_content(pane) is None

    def test_min_gap_too_small_returns_none(self):
        pane = "  Do you want to proceed?\n  Esc to cancel\n"
        assert extract_interactive_content(pane) is None


# ── is_interactive_ui ────────────────────────────────────────────────────


class TestIsInteractiveUI:
    def test_true_when_ui_present(self, sample_pane_exit_plan: str):
        assert is_interactive_ui(sample_pane_exit_plan) is True

    def test_false_when_no_ui(self, sample_pane_no_ui: str):
        assert is_interactive_ui(sample_pane_no_ui) is False

    def test_settings_is_interactive(self, sample_pane_settings: str):
        assert is_interactive_ui(sample_pane_settings) is True

    def test_false_for_empty_string(self):
        assert is_interactive_ui("") is False


# ── strip_pane_chrome ───────────────────────────────────────────────────


class TestStripPaneChrome:
    def test_strips_from_separator(self):
        lines = [
            "some output",
            "more output",
            "─" * 30,
            "❯",
            "─" * 30,
            "  [Opus 4.6] Context: 34%",
        ]
        assert strip_pane_chrome(lines) == ["some output", "more output"]

    def test_no_separator_returns_all(self):
        lines = ["line 1", "line 2", "line 3"]
        assert strip_pane_chrome(lines) == lines

    def test_short_separator_not_triggered(self):
        lines = ["output", "─" * 10, "more output"]
        assert strip_pane_chrome(lines) == lines

    def test_only_searches_last_10_lines(self):
        # Separator at line 0 with 15 lines total — outside the last-10 window
        lines = ["─" * 30] + [f"line {i}" for i in range(14)]
        assert strip_pane_chrome(lines) == lines


# ── extract_bash_output ─────────────────────────────────────────────────


class TestExtractBashOutput:
    def test_extracts_command_output(self):
        pane = "some context\n! echo hello\n⎿ hello\n"
        result = extract_bash_output(pane, "echo hello")
        assert result is not None
        assert "! echo hello" in result
        assert "hello" in result

    def test_command_not_found_returns_none(self):
        pane = "some context\njust normal output\n"
        assert extract_bash_output(pane, "echo hello") is None

    def test_chrome_stripped(self):
        pane = (
            "some context\n"
            "! ls\n"
            "⎿ file.txt\n"
            + "─" * 30
            + "\n"
            + "❯\n"
            + "─" * 30
            + "\n"
            + "  [Opus 4.6] Context: 34%\n"
        )
        result = extract_bash_output(pane, "ls")
        assert result is not None
        assert "file.txt" in result
        assert "Opus" not in result

    def test_prefix_match_long_command(self):
        pane = "! long_comma…\n⎿ output\n"
        result = extract_bash_output(pane, "long_command_that_gets_truncated")
        assert result is not None
        assert "output" in result

    def test_trailing_blank_lines_stripped(self):
        pane = "! echo hi\n⎿ hi\n\n\n"
        result = extract_bash_output(pane, "echo hi")
        assert result is not None
        assert not result.endswith("\n")


# Historical note: TestParseToolFromStatus and TestExtractPermissionContextWithPaneText
# were removed here along with parse_tool_from_status / extract_permission_context
# in terminal_parser.py. Those helpers existed to enrich permission prompts with
# the originating tool name and path so the old prompt UI could render "Allow
# Write /tmp/foo?" with direct Allow/Deny buttons. That UI is gone — all
# interactive prompts now render uniformly as a pane screenshot plus a
# ↑/↓/⏎/⎋/🔄 nav keyboard (see handlers/interactive_ui.py), so the extractor
# helpers have no callers and their tests had no meaningful assertion target.


class TestUnrecognizedStatusCanary:
    """A status line that matches neither the done-form nor the live-form
    means the Claude Code TUI render changed — every detector downstream
    degrades silently, so is_claude_working must WARN (rate-limited)."""

    def test_unknown_status_logs_warning(self, caplog):
        import logging as logging_mod

        from kikubot import terminal_parser as tp

        tp._unrecognized_status_seen.clear()
        pane = (
            "some output\n✻ Mysterious new format without counters\n"
            + "─" * 40
            + "\n❯ \n"
        )
        with caplog.at_level(logging_mod.WARNING, logger="kikubot.terminal_parser"):
            assert tp.is_claude_working(pane) is False
        assert any("Unrecognized" in r.message for r in caplog.records)

    def test_known_done_form_does_not_warn(self, caplog):
        import logging as logging_mod

        from kikubot import terminal_parser as tp

        tp._unrecognized_status_seen.clear()
        pane = "✻ Cooked for 12s\n" + "─" * 40 + "\n❯ \n"
        with caplog.at_level(logging_mod.WARNING, logger="kikubot.terminal_parser"):
            assert tp.is_claude_working(pane) is False
        assert not caplog.records

    def test_warning_is_rate_limited(self, caplog):
        import logging as logging_mod

        from kikubot import terminal_parser as tp

        tp._unrecognized_status_seen.clear()
        pane = "✻ Weird status\n" + "─" * 40 + "\n❯ \n"
        with caplog.at_level(logging_mod.WARNING, logger="kikubot.terminal_parser"):
            tp.is_claude_working(pane)
            tp.is_claude_working(pane)
        assert len([r for r in caplog.records if "Unrecognized" in r.message]) == 1

    def test_first_warning_fires_on_freshly_booted_clock(self, caplog, monkeypatch):
        """monotonic() counts from boot; with uptime <1h a 0.0 not-seen
        sentinel reads as "logged recently" and mutes the first warning
        (bit CI runners and post-reboot hosts)."""
        import logging as logging_mod

        from kikubot import terminal_parser as tp

        tp._unrecognized_status_seen.clear()
        monkeypatch.setattr(tp.time, "monotonic", lambda: 500.0)
        pane = "✻ Weird status\n" + "─" * 40 + "\n❯ \n"
        with caplog.at_level(logging_mod.WARNING, logger="kikubot.terminal_parser"):
            assert tp.is_claude_working(pane) is False
        assert any("Unrecognized" in r.message for r in caplog.records)


class TestHasQueuedMessages:
    """has_queued_messages: detect Claude Code's buffered-input hint."""

    def test_queued_hint_present(self):
        from kikubot.terminal_parser import has_queued_messages

        pane = (
            "❄ Swooping… (7m 45s · ↓ 38.5k tokens)\n"
            "┃ queued text line\n"
            "❯ Press up to edit queued messages\n"
            + "─" * 60
            + "\n  Opus 4.8 (1M context)\n"
        )
        assert has_queued_messages(pane) is True

    def test_no_queue_when_drained(self):
        from kikubot.terminal_parser import has_queued_messages

        pane = "❄ Swooping… (7m 45s · ↓ 38.5k tokens)\n" + "─" * 60 + "\n❯ \n"
        assert has_queued_messages(pane) is False

    def test_empty_pane(self):
        from kikubot.terminal_parser import has_queued_messages

        assert has_queued_messages("") is False

    def test_phrase_in_old_transcript_above_chrome_is_ignored(self):
        from kikubot.terminal_parser import has_queued_messages

        # "queued messages" far up in scrollback (not the bottom input chrome)
        # must not false-fire — only the last lines (the input area) are scanned.
        pane = (
            "  some old output mentioning queued messages here\n"
            + "\n" * 20
            + "❄ Swooping… (1m · ↓ 1k tokens)\n"
            + "─" * 60
            + "\n❯ \n  Opus 4.8\n"
        )
        assert has_queued_messages(pane) is False


class TestUltracodeLabeledSeparator:
    """Regression: is_claude_working was blind to ultracode-mode panes — the
    input-box top border carries a label ("──── ultracode ─") and a "⎿ Tip"
    line sits between the spinner and the border. Captured live 2026-06-17."""

    BUSY = (
        "✢ Propagating… (2m 22s · ↓ 1.0k tokens)\n"
        "  ⎿  Tip: Use /btw to ask a quick side question without interrupting\n"
        "\n" + "─" * 88 + " ultracode ─\n"
        "❯ \n" + "─" * 100 + "\n"
        "  лимит ░ 9%  контекст ▓ 40%  ↑402k ↓0k  $12.34   /rc active\n"
        "  Opus 4.8 (1M context)\n"
        "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
    )

    def test_labeled_separator_recognized(self):
        from kikubot.terminal_parser import _is_chrome_separator

        assert _is_chrome_separator("─" * 88 + " ultracode ─") is True
        assert _is_chrome_separator("─" * 88 + " /rc active ─") is True
        assert _is_chrome_separator("─" * 100) is True
        # prose that merely contains dashes is not chrome
        assert _is_chrome_separator("a long sentence — with an em dash in it") is False

    def test_busy_ultracode_detected_working(self):
        from kikubot.terminal_parser import is_claude_working, parse_status_line

        assert parse_status_line(self.BUSY) == "Propagating… (2m 22s · ↓ 1.0k tokens)"
        assert is_claude_working(self.BUSY) is True

    def test_idle_ultracode_done_marker(self):
        from kikubot.terminal_parser import is_claude_working

        idle = (
            "✻ Cooked for 44s\n"
            "\n" + "─" * 88 + " ultracode ─\n"
            "❯ \n" + "─" * 100 + "\n"
            "  Opus 4.8 (1M context)\n"
        )
        assert is_claude_working(idle) is False


# ── is_tui_ready ─────────────────────────────────────────────────────────


class TestIsTuiReady:
    """The post-restart screenshot waits on this: True once Claude Code's
    input box (chrome separator) has rendered, False while it's still
    booting (empty/black pane)."""

    def test_rendered_prompt_is_ready(self):
        assert is_tui_ready(_pane()) is True

    def test_splash_with_input_box_is_ready(self):
        # Fresh `claude` splash: banner, blank rows, then the input box.
        splash = (
            " ▐▛███▜▌   Claude Code v2.1.181\n"
            "▝▜█████▛▘  Opus 4.8 (1M context) · Claude Max\n"
            "  ▘▘ ▝▝    /workspace\n"
            "\n" + "─" * 100 + "\n"
            "❯ \n" + "─" * 100 + "\n"
            "  Opus 4.8 (1M context)\n"
        )
        assert is_tui_ready(splash) is True

    def test_empty_pane_not_ready(self):
        assert is_tui_ready("") is False
        assert is_tui_ready("   \n  \n\n") is False

    def test_booting_pane_no_input_box_not_ready(self):
        # Mid-boot: some output but the input box hasn't drawn yet.
        assert is_tui_ready("loading mcp servers...\nstarting up\n") is False

    def test_labeled_separator_is_ready(self):
        # ultracode/`/rc active` label on the input-box border still counts.
        pane = "❯ \n" + "─" * 88 + " ultracode ─\n" + "─" * 100 + "\n"
        assert is_tui_ready(pane) is True

    def test_input_box_at_top_with_blank_padding_below_is_ready(self):
        # A FRESH session (no transcript) draws the splash + input box near
        # the top of a tall (50-row) pane, with the rest blank. A bottom-only
        # scan misses the separator — this is the live regression the
        # whole-pane search fixes.
        pane = (
            " ▐▛███▜▌   Claude Code v2.1.181\n"
            "  ▘▘ ▝▝    /workspace\n" + "─" * 100 + "\n"
            "❯ \n" + "─" * 100 + "\n"
            "  Opus 4.8 (1M context)\n"
            "  ⏵⏵ bypass permissions on (shift+tab to cycle) · ← for agents\n"
            + "\n"
            * 40  # blank padding to the bottom of the pane
        )
        assert is_tui_ready(pane) is True


# ── parse_login_url / LoginPrompt detection ──────────────────────────────

# Real-shaped Claude Code OAuth sign-in URL.
_LOGIN_URL = (
    "https://claude.com/cai/oauth/authorize?code=true"
    "&client_id=9d1c250a-e61b-44d9-88ed-5944d1962f5e&response_type=code"
    "&redirect_uri=https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback"
    "&scope=org%3Acreate_api_key+user%3Aprofile+user%3Ainference"
    "&code_challenge=FakePkceChallengeFakePkceChallengeFakePkc43"
    "&code_challenge_method=S256&state=FakeOauthStateValueFakeOauthStateValueFak43"
)


def _wrap(s: str, width: int = 100) -> str:
    """Split like tmux wraps a long URL with no -J: full-width rows, no spaces."""
    return "\n".join(s[i : i + width] for i in range(0, len(s), width))


def _login_pane(url_block: str) -> str:
    return (
        "  Login\n"
        "\n"
        "  Browser didn't open? Use the url below to sign in (c to copy)\n"
        "\n"
        f"{url_block}\n"
        "\n"
        "  Paste code here if prompted >\n"
        "\n"
        "  Esc to cancel\n"
    )


class TestParseLoginUrl:
    def test_reconstructs_wrapped_url(self):
        pane = _login_pane(_wrap(_LOGIN_URL))
        # sanity: the URL really did wrap (multiple rows)
        assert "\n" in _wrap(_LOGIN_URL)
        assert parse_login_url(pane) == _LOGIN_URL

    def test_unwrapped_url(self):
        pane = _login_pane(_LOGIN_URL)
        assert parse_login_url(pane) == _LOGIN_URL

    def test_osc8_hyperlink_preferred(self):
        # When Claude marks the URL clickable, the full target is in the escape
        # even if the visible label wrapped to a stub.
        pane = _login_pane(f"\x1b]8;;{_LOGIN_URL}\x1b\\sign in\x1b]8;;\x1b\\")
        assert parse_login_url(pane) == _LOGIN_URL

    def test_strips_sgr_color(self):
        pane = _login_pane("\x1b[34m" + _wrap(_LOGIN_URL) + "\x1b[0m")
        assert parse_login_url(pane) == _LOGIN_URL

    def test_not_a_login_screen(self):
        assert parse_login_url("just some pane\nhttps://example.com\n") is None

    def test_empty(self):
        assert parse_login_url("") is None


class TestLoginPromptDetection:
    def test_detected_as_interactive_ui(self):
        pane = _login_pane(_wrap(_LOGIN_URL))
        assert is_interactive_ui(pane) is True

    def test_extract_names_loginprompt(self):
        pane = _login_pane(_wrap(_LOGIN_URL))
        content = extract_interactive_content(pane)
        assert content is not None
        assert content.name == "LoginPrompt"

    def test_detected_without_esc_to_cancel_hint(self):
        """Regression: Claude Code v2.1.197 dropped the trailing
        `Esc to cancel` hint from the OAuth URL screen. The old classifier
        keyed on it as the bottom marker and silently returned None, so the
        URL was never surfaced. The pattern now uses top markers only
        (no-bottom mode) and this new-shape screen classifies correctly.
        """
        pane = (
            "  Browser didn't open? Use the url below to sign in (c to copy)\n"
            "\n"
            f"{_wrap(_LOGIN_URL)}\n"
            "\n"
            "  Paste code here if prompted >\n"
        )
        content = extract_interactive_content(pane)
        assert content is not None
        assert content.name == "LoginPrompt"
        assert parse_login_url(pane) == _LOGIN_URL


# Claude Code 2.1.346's sign-in screen: a short URL, «URL» in capitals, and
# the paste field's `>` on a row of its own under its label.
_SHORT_LOGIN_URL = (
    "https://claude.ai/oauth/authorize?FakeOpaqueRequestIdFakeOpaqueRequestId43"
)


def _login_pane_346(tail: str = "esc to go back") -> str:
    return (
        " Browser didn't open? Use the URL below to sign in (c to copy)\n"
        f"\x1b]8;id=x;{_SHORT_LOGIN_URL}\x1b\\{_SHORT_LOGIN_URL}\x1b]8;;\x1b\\\n"
        "\n"
        " Paste code here if prompted\n"
        " >\n"
        "\n"
        f"{tail}\n"
    )


class TestLoginPromptOwnField:
    """The paste field's lone `>` is not the agent's input box: taken for one,
    it hid the screen above it and the sign-in link never reached the chat."""

    def test_new_screen_detected_with_its_url(self):
        pane = _login_pane_346()
        content = extract_interactive_content(pane)
        assert content is not None and content.name == "LoginPrompt"
        assert content.is_login
        assert parse_login_url(pane) == _SHORT_LOGIN_URL

    def test_after_a_wrong_code(self):
        pane = _login_pane_346(
            " ✘ That doesn't look like the full code.\n"
            "   Copy all of it, including the # in the middle.\n"
            " esc to continue without logging in"
        )
        content = extract_interactive_content(pane)
        assert content is not None and content.name == "LoginPrompt"

    def test_quoted_screen_above_the_composer_stays_transcript(self):
        quote = _login_pane_346().replace("esc to go back\n", "")
        pane = (
            f"● The screen looked like this:\n{quote}\n{'─' * 40}\n❯\xa0\n{'─' * 40}\n"
        )
        assert extract_interactive_content(pane) is None


class TestLoginConfirmDetection:
    """The screen AFTER the code is accepted ("Login successful. Press Enter
    to continue…") is a real keypress step. Until it was patterned, nothing
    matched it: the poll saw "no interactive UI", deleted the photo + ⏎
    keyboard, and the user had to reopen the agent panel by hand to finish
    signing in.
    """

    def test_success_with_email_row(self):
        pane = (
            "  Login\n"
            "\n"
            "  Logged in as user@example.com\n"
            "  Login successful. Press Enter to continue…\n"
        )
        content = extract_interactive_content(pane)
        assert content is not None
        assert content.name == "LoginConfirm"

    def test_success_without_email_row(self):
        """One-line form (no e-mail on the account) — min_gap=0 lets the
        marker line close its own region."""
        pane = "  Login\n\n  Login successful. Press Enter to continue…\n"
        content = extract_interactive_content(pane)
        assert content is not None
        assert content.name == "LoginConfirm"

    def test_oauth_error_retry(self):
        pane = "  OAuth error: Token exchange failed\n\n  Press Enter to retry.\n"
        content = extract_interactive_content(pane)
        assert content is not None
        assert content.name == "LoginConfirm"

    def test_agent_prose_quoting_the_screen_is_not_a_widget(self):
        """The bug this pattern's ``tail_only`` exists for (hit live): an
        answer *about* the login screen quoted its wording, the pane showed
        that quote, and the topic pinned itself in interactive mode — every
        message the user sent came back as "agent is waiting in a dialog".
        A quote always has the input box / status chrome drawn below it.
        """
        pane = _pane(
            "  Экран после ввода кода —",
            "",
            "  Logged in as user@example.com",
            "  Login successful. Press Enter to continue…",
            "",
            "  — не совпадал ни с одним паттерном.",
        )
        assert is_interactive_ui(pane) is False

    def test_answered_transcript_line_is_not_a_widget(self):
        """Regression guard: once answered, the widget unmounts and the
        transcript keeps only the short system line. Matching that would pin
        the topic in interactive mode and block typed messages."""
        pane = "> /login\n  ⎿  Login successful\n─────\n❯ \n"
        assert is_interactive_ui(pane) is False

    # Claude Code 2.1.345 (captured live, then trimmed): a ▔ rule on top, the
    # rows in a pane, and an «esc to cancel» footer under «Press Enter».
    _PANE_RULE = "▔" * 60

    def test_success_with_esc_footer(self):
        """The regression: the footer row made «esc to cancel» the pane's last
        line, nothing matched, and the photo + ⏎ vanished mid sign-in."""
        pane = (
            f"{self._PANE_RULE}\n"
            "  Login\n"
            "\n"
            "  Logged in as user@example.com\n"
            "  Login successful. Press Enter to continue…\n"
            "\n"
            "  esc to cancel\n"
        )
        content = extract_interactive_content(pane)
        assert content is not None
        assert content.name == "LoginConfirm"

    def test_oauth_error_with_cross_and_wrapped_message(self):
        pane = (
            f"{self._PANE_RULE}\n"
            "  Login\n"
            "\n"
            "  ✘ OAuth error: That code wasn't accepted. It may be incomplete,\n"
            "    expired, already used, or from an earlier sign-in attempt.\n"
            "    Sign in again to get a new code.\n"
            "\n"
            "  Press Enter to retry\n"
            "\n"
            "  esc to cancel\n"
        )
        content = extract_interactive_content(pane)
        assert content is not None
        assert content.name == "LoginConfirm"

    def test_quoted_footer_screen_is_not_a_widget(self):
        """Quoting the whole new screen, footer included, still has the input
        box below it — the footer is no longer the pane's last row."""
        pane = _pane(
            "  Logged in as user@example.com",
            "  Login successful. Press Enter to continue…",
            "",
            "  esc to cancel",
        )
        assert is_interactive_ui(pane) is False

    def test_url_screen_capitalised_url_header(self):
        """2.1.345 says «Use the URL below»; the header alone must still
        name the screen when the paste row is cut off."""
        pane = (
            "  Login\n"
            "\n"
            "  Browser didn't open? Use the URL below to sign in (c to copy)\n"
            "\n"
            f"{_wrap(_LOGIN_URL)}\n"
        )
        content = extract_interactive_content(pane)
        assert content is not None
        assert content.name == "LoginPrompt"

    def test_url_screen_still_wins(self):
        """The sign-in URL screen keeps its own name (URL surfacing keys on
        it) — the new pattern must not shadow it."""
        pane = _login_pane(_wrap(_LOGIN_URL))
        content = extract_interactive_content(pane)
        assert content is not None
        assert content.name == "LoginPrompt"


# ── detect_model_switch ──────────────────────────────────────────────────


class TestDetectModelSwitch:
    """Fable 5's safeguard notice ("Switched to Opus 4.8.") lives in the pane
    transcript only, never the JSONL — the status poll catches it here."""

    def test_full_wrapped_notice_returns_model(self):
        # Word-wrapped exactly as the pane renders it (4 rows for one sentence).
        pane = (
            "● Fable 5's safeguards flagged this message. The safeguards are "
            "intentionally broad right now and\n"
            "  may flag safe and routine coding, cybersecurity, or biology work. "
            "These measures let us bring you\n"
            "  Mythos-level capabilities sooner, and we're working to refine "
            "them. Switched to Opus 4.8. Send\n"
            "  feedback with /feedback or Learn more\n"
            "  └ Tip: You can configure model switch behavior in /config\n"
        )
        # Not clipped to "Opus 4" at the "4.8" dot.
        assert detect_model_switch(pane) == "Opus 4.8"

    def test_model_at_end_no_trailing_sentence(self):
        pane = "safeguards flagged this message ... Switched to Opus 4.8."
        assert detect_model_switch(pane) == "Opus 4.8"

    def test_notice_present_but_model_unparseable_returns_empty(self):
        # Empty string (falsy) signals "notice present, name unknown" so the
        # caller still notifies (with a generic model label).
        assert detect_model_switch("safeguards flagged this message, no target") == ""

    def test_no_notice_returns_none(self):
        # The word "safeguards" alone in a transcript must not false-fire.
        pane = "esc to interrupt · a normal reply mentioning safeguards in prose."
        assert detect_model_switch(pane) is None

    def test_empty_pane_returns_none(self):
        assert detect_model_switch("") is None


# ── Codex terminal detection (is_codex_working / has_codex_queued / ChoiceMenu) ──
#
# Synthetic panes mirroring the live Codex TUI (cwd genericised for the public
# repo). Codex has NO ─ chrome separator: its status line sits a few rows above
# the input box, and the input footer is "<model> · <cwd>".

_CODEX_IDLE = (
    "› write an essay about TCP\n"
    "• TCP/IP is a family of networking protocols used across the internet.\n"
    "\n"
    "› Summarize recent commits\n"
    "  gpt-5.5 medium · /home/user/project\n"
)

_CODEX_WORKING = (
    "› write an essay about TCP\n"
    "• TCP/IP is a family of networking protocols used across the internet.\n"
    "◦ Working (4s • esc to interrupt)\n"
    "\n"
    "› Summarize recent commits\n"
    "  gpt-5.5 medium · /home/user/project\n"
)

_CODEX_QUEUED = (
    "◦ Working (7s • esc to interrupt)\n"
    "  ↳ and also mention quantum computing\n"
    "• Messages to be submitted after next tool call "
    "(press esc to interrupt and send immediately)\n"
    "› Summarize recent commits\n"
    "  gpt-5.5 medium · /home/user/project\n"
)

_CODEX_APPROVAL = (
    "• Running ls -la\n"
    "  Would you like to run the following command?\n"
    "  Environment: local\n"
    "  $ ls -la\n"
    "› 1. Yes, proceed (y)\n"
    "  2. Yes, and don't ask again (p)\n"
    "  3. No, and tell Codex what to do differently (esc)\n"
    "  Press enter to confirm or esc to cancel\n"
)


class TestIsCodexWorking:
    def test_working_counter_detected(self):
        assert is_codex_working(_CODEX_WORKING) is True

    def test_idle_not_working(self):
        assert is_codex_working(_CODEX_IDLE) is False

    def test_the_footer_says_busy_before_the_status_line(self):
        # A turn's first second: the status line isn't drawn yet.
        pane = _CODEX_IDLE.rstrip("\n") + "\n  ← for agents · esc to interrupt\n"
        assert is_codex_working(pane) is True

    @pytest.mark.parametrize("clock", ["1m 2s", "12m 05s", "1h 2m 3s"])
    def test_a_turn_past_a_minute_is_working(self, clock: str):
        # The counter grows minutes (0.179, captured live): every turn past
        # a minute used to read as idle.
        pane = _CODEX_WORKING.replace("(4s ", f"({clock} ")
        assert is_codex_working(pane) is True

    def test_queued_pane_still_working(self):
        # A queued message arrives mid-turn — the agent is still busy.
        assert is_codex_working(_CODEX_QUEUED) is True

    def test_empty_not_working(self):
        assert is_codex_working("") is False

    def test_bare_interrupt_phrase_in_prose_not_working(self):
        # "esc to interrupt" as prose (NOT the "(Ns • esc to interrupt)"
        # counter form) must not read as busy — mirrors is_claude_working's guard.
        pane = (
            "• We discussed how esc to interrupt works in the codex TUI.\n"
            "› Summarize recent commits\n"
            "  gpt-5.5 medium · /home/user/project\n"
        )
        assert "esc to interrupt" in pane
        assert is_codex_working(pane) is False

    def test_claude_status_line_not_matched(self):
        # Claude's "(3m 13s · … esc to interrupt)" — the first counter token is
        # "3m", so codex's "(Ns • esc to interrupt)" anchor doesn't match. The
        # two detectors stay separate; dispatch is by WindowState.runtime.
        pane = _pane("✶ Orbiting… (3m 13s · ↓ 13.9k tokens · esc to interrupt)")
        assert is_codex_working(pane) is False


class TestHasCodexQueuedMessages:
    def test_queued_detected(self):
        assert has_codex_queued_messages(_CODEX_QUEUED) is True

    def test_idle_not_queued(self):
        assert has_codex_queued_messages(_CODEX_IDLE) is False

    def test_working_no_queue_not_queued(self):
        assert has_codex_queued_messages(_CODEX_WORKING) is False

    def test_empty_not_queued(self):
        assert has_codex_queued_messages("") is False


class TestChoiceMenu:
    """The generic numbered-choice menu — surfaces ANY agent CLI's pick-an-
    option prompt (codex approval, model pickers, …) via the shared photo+nav
    keyboard, with no per-menu pattern."""

    def test_codex_approval_detected(self):
        res = extract_interactive_content(_CODEX_APPROVAL)
        assert res is not None
        assert res.name == "ChoiceMenu"
        assert is_interactive_ui(_CODEX_APPROVAL) is True

    def test_codex_update_prompt_with_its_terse_footer(self):
        # Codex 0.167's update prompt: «Update now» is preselected, so a
        # message typed into it unseen updated and quit the agent.
        pane = (
            "  Update available · 1.0.0 → 1.1.0\n"
            "  Release notes: https://example.com/releases/latest\n"
            "\n"
            "› 1. Update now (runs `brew upgrade --cask codex`)\n"
            "  2. Skip\n"
            "  3. Skip until next version\n"
            "\n"
            "  enter continue · esc skip\n" + "\n" * 20
        )
        res = extract_interactive_content(pane)
        assert res is not None and res.name == "ChoiceMenu"

    def test_prose_mentioning_enter_continue_is_not_a_menu(self):
        pane = "• Press the key: enter continue · then wait\n› \n  gpt · ~/p\n"
        assert is_interactive_ui(pane) is False

    def test_codex_idle_output_not_menu(self):
        assert is_interactive_ui(_CODEX_IDLE) is False

    def test_codex_working_output_not_menu(self):
        assert is_interactive_ui(_CODEX_WORKING) is False

    def test_user_message_prefix_not_menu(self):
        # `› ` also prefixes echoed user messages; a cursor on plain text
        # (`› tell me…`, no digit) must NOT be read as a menu.
        pane = "› tell me about TCP handshakes\n  gpt-5.5 medium · /home/user/project\n"
        assert is_interactive_ui(pane) is False

    def test_plain_numbered_prose_not_menu(self):
        # Numbered prose the agent writes ("1. foo / 2. bar") has no cursor
        # glyph on the line → not a menu.
        pane = (
            "• Here are the steps:\n"
            "  1. First do this\n"
            "  2. Then do that\n"
            "› Summarize recent commits\n"
            "  gpt-5.5 medium · /home/user/project\n"
        )
        assert is_interactive_ui(pane) is False


# Claude Code 2.1.345's /auto-mode-setup wizard (captured live, trimmed).
_AUTO_MODE_WIZARD_HEAD = (
    "▔" * 60 + "\n"
    "  Teach auto mode about your environment?\n"
    "\n"
    "  Claude Code reads this project, your recent Claude sessions, and\n"
    "  optionally your shell history and other repositories.\n"
    "\n"
)


class TestCursorMenu:
    """A menu with bare rows under the cursor (no «1.»): ChoiceMenu can't see
    it, so before this pattern the topic got no photo at all."""

    def test_auto_mode_wizard_cursor_on_toggle(self):
        pane = _AUTO_MODE_WIZARD_HEAD + (
            "    How you use Claude here     Mixed\n"
            "  ❯ Also scan shell history     on\n"
            "    Also scan your other repos  off\n"
            "\n"
            "    Continue\n"
            "\n"
            "  ↑/↓ to navigate · space to toggle · esc to cancel\n"
        )
        res = extract_interactive_content(pane)
        assert res is not None and res.name == "CursorMenu"
        # An unknown preselect: a 👍 must not pick it.
        assert res.confirm_keys == ()

    def test_auto_mode_wizard_cursor_on_continue(self):
        pane = _AUTO_MODE_WIZARD_HEAD + (
            "    How you use Claude here     Mixed\n"
            "    Also scan shell history     on\n"
            "    Also scan your other repos  off\n"
            "\n"
            "  ❯ Continue\n"
            "\n"
            "  ↑/↓ to navigate · enter to continue · esc to cancel\n"
        )
        res = extract_interactive_content(pane)
        assert res is not None and res.name == "CursorMenu"

    def test_numbered_menu_stays_choice_menu(self):
        res = extract_interactive_content(_CODEX_APPROVAL)
        assert res is not None and res.name == "ChoiceMenu"

    def test_idle_composer_placeholder_is_not_a_menu(self):
        """«❯ Try "…"» is the idle input box. Even with a footer that happens
        to end the pane, the box's border rule sits between them."""
        pane = (
            "  Auto mode lets Claude handle permission prompts automatically.\n"
            f"{_SEP}\n"
            '❯ Try "write a test for <filepath>"\n'
            f"{_SEP}\n"
            "  esc to cancel\n"
        )
        assert is_interactive_ui(pane) is False

    def test_quoted_wizard_is_not_a_menu(self):
        """An answer quoting the wizard has the input box drawn below it."""
        pane = _pane(
            "  ❯ Also scan shell history     on",
            "",
            "  ↑/↓ to navigate · space to toggle · esc to cancel",
        )
        assert is_interactive_ui(pane) is False


# ── Grok terminal detection (GrokApproval / GrokLogin patterns) ──────────

_GROK_APPROVAL = (
    "     ◆ user_prompt_submit  [hooks: 1]\n"
    "     ◆ Thought for 2.4s\n"
    "\n"
    "    ◆ Remove test directory… 3.1s          7.0s ⇣14.6k [↓][stop]\n"
    "\n"
    "  ┃\n"
    "  ┃  Remove test directory\n"
    "  ┃  rm -rf /home/user/project/subdir\n"
    "  ┃\n"
    "  ┃  1 (●) Yes, and don't ask again for anything (always-approve mode)\n"
    "  ┃  2 (○) Yes, proceed\n"
    "  ┃  3 (○) No, reject (type to add feedback)\n"
    "  ┃\n"
    "\n"
    "  1/3:select  │  Ctrl+o:always-approve  │  Ctrl+c:cancel\n"
)

_GROK_LOGIN = (
    "                     Approve in your browser to finish signing in.\n"
    "\n"
    "                                    GRTC-1234\n"
    "\n"
    "                     Make sure your browser shows this code.\n"
    "\n"
    "                     If it doesn't open, click here to copy.\n"
    "\n"
    "               Copying not working? Click here to show full URL.\n"
    "\n"
    "                            Waiting for approval...\n"
    "\n"
    "                                  ctrl+q  quit\n"
)

_GROK_IDLE_PANE = (
    "     pong                                            1:07 PM\n"
    "\n"
    "     Worked for 12s\n"
    "\n"
    "  ╭──────────────────────────────╮\n"
    "  │ ❯                            │\n"
    "  ╰──────────── Grok 4.5 (high) ─╯\n"
    "\n"
    "  Shift+Tab:mode  │  Ctrl+x:shortcuts\n"
)


class TestGrokApproval:
    """Grok's tool-approval prompt: radio-style numbered options + a
    "N/M:select" footer — no cursor glyph, so ChoiceMenu can't catch it."""

    def test_approval_detected(self):
        res = extract_interactive_content(_GROK_APPROVAL)
        assert res is not None
        assert res.name == "GrokApproval"
        assert is_interactive_ui(_GROK_APPROVAL) is True

    def test_idle_pane_not_approval(self):
        assert is_interactive_ui(_GROK_IDLE_PANE) is False

    def test_numbered_prose_without_radio_not_approval(self):
        pane = (
            "     Here are your options:\n"
            "     1. keep the file\n"
            "     2. delete it\n"
            "  ╭──────────────╮\n"
            "  │ ❯            │\n"
            "  ╰──────────────╯\n"
        )
        assert is_interactive_ui(pane) is False


class TestGrokLogin:
    """Grok's sign-in screen: one-time code on screen, URL behind mouse-only
    "click here" links — rebuilt from the code via the pattern's template."""

    def test_login_detected_with_code(self):
        res = extract_interactive_content(_GROK_LOGIN)
        assert res is not None
        assert res.name == "GrokLogin"
        assert res.is_login is True
        assert parse_login_code(_GROK_LOGIN) == "GRTC-1234"

    def test_url_not_in_capture_but_template_rebuilds_it(self):
        # grok 1.0.41 under tmux 3.4: the plain capture has no URL at all.
        res = extract_interactive_content(_GROK_LOGIN)
        assert res is not None
        assert parse_login_url(_GROK_LOGIN) is None
        assert res.login_url_template is not None
        assert (
            res.login_url_template.format(code="GRTC-1234")
            == "https://accounts.x.ai/oauth2/device?user_code=GRTC-1234"
        )

    def test_login_url_recovered_from_osc8(self):
        # The visible label says "click here"; the URL lives in the OSC 8
        # escape and accounts.x.ai is allowlisted.
        pane = (
            "Approve in your browser to finish signing in.\n"
            "\x1b]8;;https://accounts.x.ai/oauth2/device?user_code=AAAA-0000\x1b\\"
            "click here to copy\x1b]8;;\x1b\\\n"
            "Waiting for approval...\n"
        )
        assert (
            parse_login_url(pane)
            == "https://accounts.x.ai/oauth2/device?user_code=AAAA-0000"
        )


# ── Resume-cost dialog (ResumePrompt) ────────────────────────────────────

# Rebuilt from a live 2.1.235 capture (`claude --resume` on an old session),
# with the welcome banner and every real path/identity dropped.
_RESUME_PROMPT = (
    "❯ reply with the single word: ok\n"
    "\n"
    "⏺ ok\n"
    "\n"
    "─────\n"
    "  This session is 3h 20m old and 120k tokens.\n"
    "\n"
    "  Resuming the full session will consume a substantial portion of your "
    "usage limits. We recommend\n"
    "  resuming from a summary.\n"
    "\n"
    "  ❯ 1. Resume from summary (recommended)\n"
    "    2. Resume full session as-is\n"
    "    3. Don't ask me again\n"
    "\n"
    "  Enter to confirm · Esc to cancel\n"
)


class TestResumePrompt:
    """`claude --resume <id>` on a long-idle session opens on a cost dialog
    whose PRESELECTED option compacts the conversation. It must read as an
    interactive widget so nothing types a blind Enter into it — that used to
    happen on every resume, throwing away the context the user just chose to
    continue."""

    def test_dialog_detected(self):
        res = extract_interactive_content(_RESUME_PROMPT)
        assert res is not None
        assert res.name == "ResumePrompt"
        assert is_interactive_ui(_RESUME_PROMPT) is True

    def test_all_options_and_footer_extracted(self):
        res = extract_interactive_content(_RESUME_PROMPT)
        assert res is not None
        assert "Resume full session as-is" in res.content
        assert "Don't ask me again" in res.content
        assert "Enter to confirm" in res.content

    def test_name_survives_cursor_move(self):
        """The user taps ↓ → the cursor leaves option 1. Anchoring the
        pattern on the label (not the ❯) keeps the widget's identity stable,
        so the poll doesn't repaint the photo on every keypress."""
        moved = _RESUME_PROMPT.replace(
            "  ❯ 1. Resume from summary (recommended)\n"
            "    2. Resume full session as-is\n",
            "    1. Resume from summary (recommended)\n"
            "  ❯ 2. Resume full session as-is\n",
        )
        res = extract_interactive_content(moved)
        assert res is not None
        assert res.name == "ResumePrompt"

    def test_quoted_dialog_is_not_a_widget(self):
        """An answer *about* the dialog — cursor glyph and all, which is how
        one quotes a menu — has the input box drawn below it, so it can never
        pin the topic in interactive mode. It did once: this very report,
        typed into the topic it describes, bounced every following message
        (operator report 2026-08-19)."""
        pane = _pane(
            "  При resume Claude Code показывает:",
            "",
            "  ❯ 1. Resume from summary (recommended)",
            "    2. Resume full session as-is",
            "",
            "  Enter to confirm · Esc to cancel",
            "",
            "  — и Enter вслепую выбирал первый вариант.",
        )
        assert is_interactive_ui(pane) is False


# ── Live widget vs. a transcript quoting one ─────────────────────────────

# Folder-trust prompt, rebuilt from a live 2.1.235 capture (`claude` in a
# fresh directory) with the real path dropped. Note what is NOT below it:
# a live modal replaces the input box and the status bar entirely.
_TRUST_PROMPT = (
    "─────\n"
    " Accessing workspace:\n"
    "\n"
    " /home/user/project\n"
    "\n"
    " Quick safety check: Is this a project you created or one you trust?\n"
    "\n"
    " ❯ 1. Yes, I trust this folder\n"
    "   2. No, exit\n"
    "\n"
    " Enter to confirm · Esc to cancel\n"
)

_CODEX_MENU = (
    "  Would you like to run the following command?\n"
    "› 1. Yes, proceed (y)\n"
    "  2. Yes, and don't ask again (p)\n"
    "  3. No, and tell Codex what to do differently (esc)\n"
    "  Press enter to confirm or esc to cancel\n"
)


# Tool-permission prompt as Claude Code 2.1.235 renders it (captured live,
# file name replaced). Pinned because it is the highest-stakes widget in the
# system — a miss here means something types into it and the trailing Enter
# grants the permission — and because option 2 WRAPS, pushing the cursor row
# further from the footer than a naive fixture would.
_PERMISSION_PROMPT = (
    " Do you want to create notes.txt?\n"
    " ❯ 1. Yes\n"
    "   2. Yes, and switch to accept edits (auto-approve file edits and common file"
    " commands) for this\n"
    "      session (shift+tab)\n"
    "   3. No\n"
    "\n"
    " Esc to cancel · Tab to amend\n"
)


class TestQuotedMenuIsNotLive:
    """A cursor glyph on a numbered option is exactly what an answer QUOTING a
    menu contains — and this repo's topic is full of such answers. Each one
    used to read as a live widget, pinning the topic in interactive mode and
    bouncing every message the user sent until it scrolled off screen
    (operator report 2026-08-19). The discriminator is the input box: Claude
    Code draws it under a transcript and replaces it with a live modal."""

    def test_live_trust_prompt_detected(self):
        res = extract_interactive_content(_TRUST_PROMPT)
        assert res is not None
        assert res.name == "PermissionPrompt"

    def test_quoted_permission_menu_is_not_a_widget(self):
        pane = _pane(
            "  Фикстура плана в тестах выглядит так:",
            "",
            "   ❯ 1. Yes, and use auto mode",
            "     2. Yes, manually approve edits",
            "",
            "  Это ExitPlanMode, не PermissionPrompt.",
        )
        assert is_interactive_ui(pane) is False

    def test_quoted_menu_right_above_the_input_box(self):
        """The tightest case: the quote ends where the chrome begins, so only
        the input box separates it from the pane's bottom."""
        pane = _pane("  ❯ 1. Yes, proceed", "    2. No", "  Enter to confirm")
        assert is_interactive_ui(pane) is False

    def test_live_codex_menu_detected(self):
        res = extract_interactive_content(_CODEX_MENU)
        assert res is not None
        assert res.name == "ChoiceMenu"

    def test_live_menu_survives_cursor_on_the_last_option(self):
        moved = _CODEX_MENU.replace("› 1.", "  1.").replace("  3.", "› 3.")
        res = extract_interactive_content(moved)
        assert res is not None
        assert res.name == "ChoiceMenu"

    def test_long_menu_still_reaches_its_cursor_row(self):
        """A menu's cursor sits above every remaining option: the prose-sized
        tail window (8) is already exhausted by Claude Code's own `/model`
        picker, so menus get _MENU_TAIL_WINDOW."""
        pane = (
            "  Pick a model:\n"
            "❯ 1. First\n"
            + "".join(f"  {i}. Option {i}\n" for i in range(2, 13))
            + "  Enter to confirm · Esc to cancel\n"
        )
        res = extract_interactive_content(pane)
        assert res is not None
        assert res.name == "ChoiceMenu"

    def test_widget_below_a_quoted_prompt_row_still_live(self):
        """The guard keys on the LAST input box, not the first thing that
        looks like one — a transcript may quote a bare `>` prompt itself."""
        pane = "⏺ Пустая строка приглашения выглядит так:\n>\n\n" + _CODEX_MENU
        res = extract_interactive_content(pane)
        assert res is not None
        assert res.name == "ChoiceMenu"

    def test_live_tool_permission_prompt_detected(self):
        res = extract_interactive_content(_PERMISSION_PROMPT)
        assert res is not None
        assert res.name == "PermissionPrompt"
        assert "3. No" in res.content

    def test_quoted_tool_permission_prompt_is_not_a_widget(self):
        pane = _pane(*_PERMISSION_PROMPT.rstrip("\n").split("\n"))
        assert is_interactive_ui(pane) is False


# A PreToolUse hook's «ask» as Claude Code 2.1.353 draws it: the footer now
# ENDS with «esc to cancel», and the input box's top border, labeled with the
# session name, stays drawn under the dialog as the pane's last row.
_HOOK_ASK_2_1_353 = (
    " Bash command\n"
    " Copy the build output\n"
    "\n"
    " ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌\n"
    " │ cp -r build /home/user/project/out\n"
    " ╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌\n"
    "\n"
    " │ Hook PreToolUse:Bash requires confirmation for this command:\n"
    " │ Copying into a shared folder. [settings]\n"
    " settings.json to update hooks\n"
    "\n"
    " Do you want to proceed?\n"
    " ❯ 1. Yes\n"
    "   2. No\n"
    "\n"
    " tab to amend · ctrl+x r to report unwanted prompt · esc to cancel\n"
    + "─" * 60
    + " my-agent ─\n"
)


class TestPermissionPrompt2_1_353:
    """Unmatched, the dialog never reached the topic: the owner saw it only in
    a live terminal (2026-12-20)."""

    def test_hook_ask_detected(self):
        res = extract_interactive_content(_HOOK_ASK_2_1_353)
        assert res is not None
        assert res.name == "PermissionPrompt"
        assert res.content.startswith(" Do you want to proceed?")

    def test_menu_found_above_the_labeled_border(self):
        """The tail-only menu match skips the border, not just the dialog's
        own wording: ChoiceMenu & co. end the pane the same way."""
        pane = _HOOK_ASK_2_1_353.replace(" Do you want to proceed?\n", "")
        res = extract_interactive_content(pane)
        assert res is not None
        assert res.name == "PermissionPrompt"
        assert res.content.startswith(" ❯ 1. Yes")

    def test_bash_approval_without_the_question(self):
        pane = _HOOK_ASK_2_1_353.replace(" Do you want to proceed?\n", "").replace(
            " ❯ 1. Yes\n   2. No\n", ""
        )
        res = extract_interactive_content(pane)
        assert res is not None
        assert res.name == "BashApproval"

    def test_quoted_dialog_is_not_a_widget(self):
        pane = _pane(*_HOOK_ASK_2_1_353.rstrip("\n").split("\n"))
        assert is_interactive_ui(pane) is False

    def test_idle_box_with_labeled_border_is_not_a_widget(self):
        pane = "⏺ Готово.\n" + "─" * 60 + " my-agent ─\n❯\xa0\n" + "─" * 70 + "\n"
        assert is_interactive_ui(pane) is False


# The same gate as _TRUST_PROMPT, but as Claude Code 2.1.259 draws it:
# unnumbered rows and «No, exit» PRESELECTED (captured live 2026-09-04, real
# path dropped). Kept beside the numbered form — a version bump changed the
# render, not the meaning, and both must match.
_CLAUDE_TRUST_UNNUMBERED = (
    " Accessing workspace:\n"
    "\n"
    " /home/user/project\n"
    "\n"
    " Quick safety check: Is this a project you created or one you trust? (Like your\n"
    " own code, a well-known open source project, or work from your team). If not,\n"
    " take a moment to review what's in this folder first.\n"
    "\n"
    " Claude Code'll be able to read, edit, and execute files here.\n"
    "\n"
    " Security guide\n"
    "\n"
    " ❯ No, exit\n"
    "   Yes, I trust this folder\n"
    "\n"
    " Enter to confirm · Esc to cancel\n"
)


class TestClaudeTrustUnnumbered:
    """The gate precedes any session, so no hook fires and the pane is the only
    signal — unmatched, the pending first message was typed into it and its
    Enter took the preselected «No, exit», killing the agent on sight."""

    def test_trust_screen_detected(self):
        res = extract_interactive_content(_CLAUDE_TRUST_UNNUMBERED)
        assert res is not None
        assert res.name == "ClaudeTrust"
        assert is_interactive_ui(_CLAUDE_TRUST_UNNUMBERED) is True

    def test_blind_confirm_takes_the_trust_row_not_exit(self):
        # A plain Enter would hit «No, exit» — 👍 must step down first.
        res = extract_interactive_content(_CLAUDE_TRUST_UNNUMBERED)
        assert res is not None
        assert res.confirm_keys == ("Down", "Enter")

    def test_ordinary_pane_is_not_a_trust_screen(self):
        pane = (
            "  Reading the workspace files\n"
            "  Accessing workspace data in src/\n"
            "──────────────────────────────────────\n"
            "❯ \n"
            "──────────────────────────────────────\n"
        )
        assert is_interactive_ui(pane) is False


# ── Held cross-session message (HeldPeerMessage) ────────────────────────

# Rebuilt from a 2.1.296 screenshot; sender id, name and body are synthetic.
_HELD_PEER = (
    "● Sent the note to the other session.\n"
    "\n"
    "  Held peer message — from bridge:session_0000 (peer claims name: peer);\n"
    "  preview: «status update» — not delivered to Claude (1 held).\n"
    "\n"
    "────────────────────────────────────────\n"
    " Held message from another session\n"
    "\n"
    " Another Claude session sent a message: from bridge:session_0000 (peer claims\n"
    " name: peer)\n"
    "\n"
    " The sending session's permission mode class doesn't match this session's, so\n"
    " it wasn't delivered automatically.\n"
    "\n"
    " Message body (this is what will be delivered):\n"
    "\n"
    "  │ status update: review is in the repo\n"
    "  │ …[1 line, 120 chars total — full body will be delivered on approve]\n"
    "\n"
    " ❯ Deny — drop it and tell the sender it was declined\n"
    "   Deliver this message to Claude\n"
)


class TestHeldPeerMessage:
    """A cross-session message held for approval replaces the input box; the
    topic must see it as a dialog, or typed text piles up behind it."""

    def test_widget_detected(self):
        res = extract_interactive_content(_HELD_PEER)
        assert res is not None
        assert res.name == "HeldPeerMessage"
        assert "Message body" in res.content
        assert is_interactive_ui(_HELD_PEER) is True

    def test_detected_with_cursor_on_deliver(self):
        moved = _HELD_PEER.replace(" ❯ Deny", "   Deny").replace(
            "   Deliver", " ❯ Deliver"
        )
        res = extract_interactive_content(moved)
        assert res is not None
        assert res.name == "HeldPeerMessage"

    def test_no_blind_confirm(self):
        # Delivering is the trust decision itself — a 👍 must not make it.
        res = extract_interactive_content(_HELD_PEER)
        assert res is not None
        assert res.confirm_keys == ()

    def test_quoted_widget_is_not_a_widget(self):
        pane = _pane(
            "  Claude Code showed «Held message from another session»:",
            "",
            "  ❯ Deny — drop it and tell the sender it was declined",
            "    Deliver this message to Claude",
        )
        assert is_interactive_ui(pane) is False


# ── Unsent text left in Claude Code's input box ─────────────────────────

_SEP = "─" * 60


def _claude_pane(box: list[str]) -> str:
    return "\n".join(
        ["● earlier answer", "", _SEP, *box, _SEP, "  Opus 5.5", "  ⏵⏵ auto mode on"]
    )


class TestComposerHoldsText:
    """After Enter, the typed message must have left the box (2.1.283 once
    kept a long multi-line message there and stacked the next one on it)."""

    LONG = (
        "First line with a link https://example.com/a?b=1 to read.\n"
        "Second line asks @someone about it.\n"
        "Third line closes the message here."
    )

    def test_unsent_long_message_is_detected(self):
        pane = _claude_pane(
            [
                "❯\xa0First line with a link https://example.com/a?b=1 to read.",
                "  Second line asks @someone about it.",
                "  Third line closes the message here.",
            ]
        )
        assert composer_holds_text(pane, self.LONG) is True

    def test_soft_wrapped_box_still_matches(self):
        pane = _claude_pane(
            ["❯\xa0First line with a link https://exam", "  ple.com/a?b=1 to read."]
        )
        assert composer_holds_text(pane, self.LONG) is True

    def test_submitted_message_echoed_above_box_is_not_held(self):
        pane = "\n".join(
            ["❯ " + self.LONG, "● OK", "", _SEP, "❯\xa0", _SEP, "  Opus 5.5"]
        )
        assert composer_holds_text(pane, self.LONG) is False

    def test_prompt_suggestion_in_empty_box_is_not_our_text(self):
        pane = _claude_pane(["❯\xa0run the tests again"])
        assert composer_holds_text(pane, self.LONG) is False

    def test_collapsed_paste_placeholder_counts_as_held(self):
        pane = _claude_pane(["❯\xa0[Pasted text #1 +12 lines]"])
        assert composer_holds_text(pane, self.LONG) is True

    def test_no_box_drawn_is_not_held(self):
        assert composer_holds_text("Do you trust this folder?\n❯ 1. Yes", "x") is False


# ── what a busy screen says / that a turn is over (turn_state) ───────────


class TestScreenActivity:
    @pytest.mark.parametrize(
        ("status", "kind", "reason", "attempt", "of", "wait"),
        [
            (
                "✻ 529 Overloaded · retrying in 5s · attempt 5/10",
                "retrying",
                "overloaded",
                5,
                10,
                5,
            ),
            (
                "✻ 500 Internal server error · retrying in 15s · attempt 7/10",
                "retrying",
                "server",
                7,
                10,
                15,
            ),
            (
                "✻ API error · retrying in 22s · attempt 2/10",
                "retrying",
                "api",
                2,
                10,
                22,
            ),
            (
                "✻ Waiting for API response · will retry in 4m 7s · check your network",
                "retrying",
                "network",
                None,
                None,
                247,
            ),
            ("✻ Compacting conversation… (8s)", "compacting", "", None, None, None),
            (
                "✢ Coalescing… (20s · ↓ 2.1k tokens · still thinking with xhigh effort)",
                "thinking",
                "",
                None,
                None,
                None,
            ),
            (
                "✻ Forging… (1m 2s · ↓ 3.4k tokens · thought for 34s)",
                "writing",
                "",
                None,
                None,
                None,
            ),
        ],
    )
    def test_claude_status_lines(self, status, kind, reason, attempt, of, wait):
        act = claude_screen_activity(_pane(status))
        assert act is not None
        assert (act.kind, act.reason, act.attempt, act.of, act.next_in_sec) == (
            kind,
            reason,
            attempt,
            of,
            wait,
        )

    def test_idle_says_nothing(self):
        assert claude_screen_activity(_pane("✻ Cooked for 12s")) is None
        assert claude_screen_activity(_pane()) is None


class TestTurnEnded:
    @pytest.mark.parametrize(
        "above",
        [
            ("✻ Cooked for 5s · done 11:34 PM",),
            (
                "● Waiting 60 seconds",
                "  ⎿  Interrupted · What should Claude do instead?",
            ),
            ("∷ API Error: 500 Internal server error. This is a server-side issue",),
        ],
    )
    def test_claude_shows_the_end(self, above):
        assert claude_turn_ended(_pane(*above)) is True

    def test_claude_busy_or_blank_is_not_an_end(self):
        assert claude_turn_ended(_pane("✶ Orbiting… (3s · ↓ 12 tokens)")) is False
        assert claude_turn_ended(_pane()) is False

    def test_codex_shows_the_end(self):
        pane = _CODEX_IDLE.rstrip("\n") + "\n▸ Worked for 1m 4s • 11:30 PM\n"
        assert codex_turn_ended(pane) is True
        assert codex_turn_ended(_CODEX_WORKING) is False


class TestBackgroundCommands:
    @pytest.mark.parametrize(
        ("line", "count"),
        [
            ("✻ Cooked for 5s · done 11:34 PM · 1 shell still running", 1),
            ("  ⏵⏵ auto mode on · 4 shells, 1 monitor", 4),
            ("  ⏵⏵ auto mode on · 1 shell · ↓ to manage", 1),
            ("◦ Working (15s • esc to interrupt) · 1 background terminal running", 1),
            ("  Ran 2 shell commands", None),
        ],
    )
    def test_counts(self, line, count):
        assert background_commands(line) == count
