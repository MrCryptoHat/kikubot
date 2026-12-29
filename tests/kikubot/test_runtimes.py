"""Tests for the AgentRuntime abstraction — runtime-aware busy / queue detection.

The monitor and launch/restart paths that key on runtime are covered elsewhere
(test_session_monitor, test_callbacks); this pins the terminal-detection seam:
each runtime's is_working / has_queued_input dispatches to its own TUI chrome,
so a busy Codex pane (no ─ separator, "(Ns • esc to interrupt)" counter) is not
mistaken for idle by Claude's status-line detector, and vice-versa.
"""

import json
from types import SimpleNamespace

import pytest

from kikubot.runtimes import (
    CLAUDE,
    CODEX,
    GLM,
    GROK,
    KIMI,
    ModelOption,
    get_runtime,
    parse_model_menu,
)

_SEP = "─" * 40

# Claude: status line above a ─ chrome separator.
_CLAUDE_WORKING = (
    f"✶ Orbiting… (3m 13s · ↓ 13.9k tokens · esc to interrupt)\n{_SEP}\n  ❯ \n{_SEP}\n"
)
_CLAUDE_IDLE = f"  some reply\n{_SEP}\n  ❯ \n{_SEP}\n  [Opus 4.7] Context: 41%\n"

# Codex: no ─ separator; "(Ns • esc to interrupt)" counter above the input box.
_CODEX_WORKING = (
    "• streaming reply text\n"
    "◦ Working (4s • esc to interrupt)\n"
    "\n"
    "› Summarize recent commits\n"
    "  gpt-5.5 medium · /home/user/project\n"
)
_CODEX_IDLE = (
    "• streaming reply text\n"
    "› Summarize recent commits\n"
    "  gpt-5.5 medium · /home/user/project\n"
)
_CODEX_QUEUED = (
    "◦ Working (7s • esc to interrupt)\n"
    "• Messages to be submitted after next tool call "
    "(press esc to interrupt and send immediately)\n"
    "› Summarize recent commits\n"
    "  gpt-5.5 medium · /home/user/project\n"
)

_GROK_BOX = (
    "  ╭────────────────────────────────────────╮\n"
    "  │ ❯                                      │\n"
    "  ╰──────────────────────── Grok 4.5 (high) ─╯\n"
)
# Grok: no ─ chrome separator either; the busy signal is the status row's
# right side "<N>s ⇣<K>k [badges][stop]" pinned above the input box.
_GROK_WORKING = (
    "     ❯ Summarize recent commits                      1:07 PM\n"
    "\n"
    "    ⠙ Waiting for response… 10s              11s ⇣13.6k [stop]\n"
    "\n" + _GROK_BOX + "\n  Shift+Tab:mode  │  Esc:cancel  │  Ctrl+x:shortcuts\n"
)
_GROK_WORKING_BADGED = (
    "    ◆ Remove test directory… 3.1s        7.0s ⇣14.6k [↓][stop]\n" + _GROK_BOX
)
_GROK_IDLE = (
    "     pong                                            1:07 PM\n"
    "\n"
    "     Worked for 12s\n"
    "\n" + _GROK_BOX + "\n  Shift+Tab:mode  │  Ctrl+x:shortcuts\n"
)
_GROK_QUEUED = (
    "    #1 and after that tell me a joke\n"
    "\n"
    "    ⠹ Sleep 12 seconds then echo done… 5.4s   7.4s ⇣14.0k [↓][stop]\n"
    "\n"
    "  Queued · Enter to send now\n"
    "\n" + _GROK_BOX
)


class TestGetRuntime:
    def test_known_names(self):
        assert get_runtime("claude") is CLAUDE
        assert get_runtime("codex") is CODEX

    def test_unknown_falls_back_to_claude(self):
        # Legacy rows carry no runtime; an unrecognised value must degrade to
        # the default, never crash.
        assert get_runtime(None) is CLAUDE
        assert get_runtime("") is CLAUDE
        assert get_runtime("gemini-cli") is CLAUDE


class TestIsWorkingDispatch:
    def test_claude_detects_its_status_line(self):
        assert CLAUDE.is_working(_CLAUDE_WORKING) is True
        assert CLAUDE.is_working(_CLAUDE_IDLE) is False

    def test_codex_detects_its_counter(self):
        assert CODEX.is_working(_CODEX_WORKING) is True
        assert CODEX.is_working(_CODEX_IDLE) is False

    def test_codex_detector_blind_to_claude_chrome(self):
        # Codex has no ─ separator; a Claude working pane's "(3m 13s · …"
        # counter (first token "3m", not "Ns") doesn't match codex's anchor.
        assert CODEX.is_working(_CLAUDE_WORKING) is False

    def test_claude_detector_blind_to_codex_pane(self):
        # Codex pane has no chrome separator → Claude's status-line detector
        # finds no anchor and reports idle (the very gap this feature fixes).
        assert CLAUDE.is_working(_CODEX_WORKING) is False

    def test_grok_detects_its_status_row(self):
        assert GROK.is_working(_GROK_WORKING) is True
        assert GROK.is_working(_GROK_WORKING_BADGED) is True  # [↓][stop] badges
        assert GROK.is_working(_GROK_IDLE) is False

    def test_grok_detector_blind_to_other_runtimes(self):
        # Neither claude's status line nor codex's counter carries the
        # "⇣<tokens> … [stop]" combo grok's detector anchors on.
        assert GROK.is_working(_CLAUDE_WORKING) is False
        assert GROK.is_working(_CODEX_WORKING) is False

    def test_other_detectors_blind_to_grok_pane(self):
        # Grok's box borders pass the ─-run test, but the line above them is
        # the ❯ prompt, not a claude spinner → no false busy.
        assert CLAUDE.is_working(_GROK_WORKING) is False
        assert CODEX.is_working(_GROK_WORKING) is False


class TestHasQueuedInputDispatch:
    def test_claude_queue_hint(self):
        pane = f"  text\n{_SEP}\n  ❯ Press up to edit queued messages\n{_SEP}\n"
        assert CLAUDE.has_queued_input(pane) is True
        assert CLAUDE.has_queued_input(_CLAUDE_IDLE) is False

    def test_codex_queue_hint(self):
        assert CODEX.has_queued_input(_CODEX_QUEUED) is True
        assert CODEX.has_queued_input(_CODEX_IDLE) is False

    def test_grok_queue_hint(self):
        assert GROK.has_queued_input(_GROK_QUEUED) is True
        assert GROK.has_queued_input(_GROK_WORKING) is False
        assert GROK.has_queued_input(_GROK_IDLE) is False


class TestRuntimeMetadata:
    def test_exit_commands(self):
        assert CLAUDE.exit_command() == "/exit"
        assert CODEX.exit_command() == "/quit"
        assert GROK.exit_command() == "/quit"

    def test_names(self):
        assert CLAUDE.name == "claude"
        assert CODEX.name == "codex"
        assert GROK.name == "grok"


class TestEditToolDispatch:
    """/diff triggers on the runtime's edit tool: Claude's Edit/Write/… vs
    codex's apply_patch (a custom_tool_call). Each runtime also carries the
    header/boundary patterns that crop its native diff block."""

    def test_is_edit_tool(self):
        assert CLAUDE.is_edit_tool("Edit") is True
        assert CLAUDE.is_edit_tool("Write") is True
        assert CLAUDE.is_edit_tool("apply_patch") is False
        assert CODEX.is_edit_tool("apply_patch") is True
        assert CODEX.is_edit_tool("Edit") is False

    def test_none_name_is_not_edit(self):
        assert CLAUDE.is_edit_tool(None) is False
        assert CODEX.is_edit_tool(None) is False

    def test_both_runtimes_carry_diff_patterns(self):
        for rt in (CLAUDE, CODEX):
            assert rt.diff_header_re is not None
            assert rt.diff_boundary_re is not None


class TestCodexSandboxBypass:
    """Opt-in --dangerously-bypass-approvals-and-sandbox (config.codex_bypass_
    sandbox) — needed where codex's bundled bwrap can't initialize."""

    _SID = "019f0000-0000-7000-8000-000000000000"

    def _cfg(self, monkeypatch, bypass):
        from unittest.mock import MagicMock

        import kikubot.runtimes as rt

        monkeypatch.setattr(
            rt,
            "config",
            MagicMock(codex_command="codex", codex_bypass_sandbox=bypass),
        )

    def test_off_by_default(self, monkeypatch):
        self._cfg(monkeypatch, False)
        assert CODEX.launch_command("proj") == "codex"
        assert CODEX.launch_command("proj", self._SID) == f"codex resume {self._SID}"

    def test_on_appends_flag_to_fresh_and_resume(self, monkeypatch):
        self._cfg(monkeypatch, True)
        flag = "--dangerously-bypass-approvals-and-sandbox"
        assert CODEX.launch_command("proj") == f"codex {flag}"
        assert (
            CODEX.launch_command("proj", self._SID)
            == f"codex resume {self._SID} {flag}"
        )


class TestGlmRuntime:
    """GLM = Claude Code launched with a z.ai settings overlay; everything but
    the launch line is Claude's."""

    _SID = "0a1b2c3d-0000-4000-8000-000000000000"

    def _cfg(self, monkeypatch, settings="/cfg/glm settings.json"):
        from pathlib import Path
        from unittest.mock import MagicMock

        import kikubot.runtimes as rt

        monkeypatch.setattr(
            rt,
            "config",
            MagicMock(
                claude_command="claude",
                glm_settings_path=Path(settings),
                kimi_settings_path=Path("/cfg/kimi.json"),
                usage_limits_enabled=False,
            ),
        )

    def test_launch_adds_settings_overlay(self, monkeypatch):
        self._cfg(monkeypatch)
        assert (
            GLM.launch_command("proj")
            == "claude --settings '/cfg/glm settings.json' --name proj"
        )
        assert GLM.launch_command("proj", self._SID).endswith(
            f"--name proj --resume {self._SID}"
        )

    def test_claude_launch_keeps_its_own_settings(self, monkeypatch):
        from pathlib import Path

        import kikubot.agent_status as ast

        self._cfg(monkeypatch)
        monkeypatch.setattr(
            ast, "write_agent_settings", lambda **_: Path("/k/agent-settings.json")
        )
        assert CLAUDE.launch_command("proj") == (
            "claude --settings /k/agent-settings.json --name proj"
        )

    async def test_no_second_transcript_pass(self):
        # Claude's pass already delivers GLM sessions (same hook/session_map);
        # a second one here would double every reply.
        assert await GLM.iter_transcripts(None, None, {self._SID}) == []

    async def test_no_second_version_canary(self):
        assert await GLM.cli_version() is None

    def test_claude_shaped_capabilities(self):
        assert GLM.name == "glm"
        assert GLM.uses_session_map is True
        assert GLM.exit_command() == "/exit"
        assert GLM.panel_actions == CLAUDE.panel_actions
        assert GLM.picker_icon == "🟢"
        assert get_runtime("glm") is GLM


class TestKimiRuntime:
    """Kimi = Claude Code with a Moonshot settings overlay — the same
    ClaudeCompatRuntime as GLM, its own settings file."""

    _SID = "0a1b2c3d-0000-4000-8000-000000000000"

    def _cfg(self, monkeypatch):
        from pathlib import Path
        from unittest.mock import MagicMock

        import kikubot.runtimes as rt

        monkeypatch.setattr(
            rt,
            "config",
            MagicMock(
                claude_command="claude",
                glm_settings_path=Path("/cfg/glm.json"),
                kimi_settings_path=Path("/cfg/kimi settings.json"),
                usage_limits_enabled=False,
            ),
        )

    def test_launch_uses_its_own_settings_file(self, monkeypatch):
        self._cfg(monkeypatch)
        assert (
            KIMI.launch_command("proj")
            == "claude --settings '/cfg/kimi settings.json' --name proj"
        )
        assert KIMI.launch_command("proj", self._SID).endswith(
            f"--name proj --resume {self._SID}"
        )

    async def test_no_second_transcript_pass_or_canary(self):
        assert await KIMI.iter_transcripts(None, None, {self._SID}) == []
        assert await KIMI.cli_version() is None

    def test_claude_shaped_capabilities(self):
        assert KIMI.name == "kimi"
        assert KIMI.display_name == "Kimi"
        assert KIMI.uses_session_map is True
        assert KIMI.exit_command() == "/exit"
        assert KIMI.panel_actions == CLAUDE.panel_actions
        assert KIMI.statusline_tap is False
        assert KIMI.model_aliases == ()
        assert KIMI.picker_icon == "🟣"
        assert get_runtime("kimi") is KIMI


class TestImageInput:
    """Claude reads an image from a text marker; Codex attaches the path in its
    composer (native multimodal, client-side read → bypasses the sandbox)."""

    def test_claude_uses_text_marker(self):
        assert CLAUDE.native_image_input is False
        assert CLAUDE.image_marker("/p/x.jpg") == "(image attached: /p/x.jpg)"

    def test_codex_uses_native_composer(self):
        assert CODEX.native_image_input is True
        assert CODEX.composer_image_token == "[Image #"


class TestPickerIcon:
    """Tab colours: Codex 🔵, Claude Code 🟠, Grok ⚫ (per operator preference)."""

    def test_icons(self):
        assert CLAUDE.picker_icon == "🟠"
        assert CODEX.picker_icon == "🔵"
        assert GROK.picker_icon == "⚫"


class TestBootstrapCapabilities:
    """Window-bootstrap divergence is capabilities, never name comparisons —
    a third runtime with its own hook must not inherit codex's treatment just
    for not being named "claude"."""

    def test_session_map(self):
        assert CLAUDE.uses_session_map is True
        assert CODEX.uses_session_map is False
        # Grok's Claude-compat hook scan runs `kikubot hook`, but its camelCase
        # payload makes the hook no-op — tracked by cwd like codex.
        assert GROK.uses_session_map is False

    def test_first_message_forward(self):
        # Codex can open on its sign-in menu — blind typing + Enter would pick
        # a menu option the user never chose. Grok's welcome screen has a LIVE
        # composer (verified 0.2.111), so forwarding is safe there.
        assert CLAUDE.auto_forward_first_message is True
        assert CODEX.auto_forward_first_message is False
        assert GROK.auto_forward_first_message is True

    def test_interrupt_keys(self):
        # Codex must not get the trailing Ctrl-C: on its TUI an idle Ctrl-C
        # arms the quit sequence instead of being a no-op. Same for grok
        # (Ctrl-C clears the draft / escalates toward quit).
        assert CLAUDE.interrupt_keys == ("Escape", "C-c")
        assert CODEX.interrupt_keys == ("Escape",)
        assert GROK.interrupt_keys == ("Escape",)

    def test_ready_message_keys(self):
        assert CLAUDE.ready_message_key(resumed=False) == "bot.window_ready"
        assert CLAUDE.ready_message_key(resumed=True) == "bot.window_resumed"
        # Codex explains its sign-in flow for fresh AND resumed windows.
        assert CODEX.ready_message_key(resumed=False) == "bot.window_codex_ready"
        assert CODEX.ready_message_key(resumed=True) == "bot.window_codex_ready"
        # Grok launches straight into a usable composer — default messages fit.
        assert GROK.ready_message_key(resumed=False) == "bot.window_ready"
        assert GROK.ready_message_key(resumed=True) == "bot.window_resumed"

    def test_grok_panel_set(self):
        # Probed live on 0.2.111 — /mcps is grok's MCP command (plural).
        assert GROK.supports_panel_action("background") is True
        assert GROK.supports_panel_action("rewind") is False
        assert GROK.panel_slash("mcp") == "/mcps"
        assert GROK.panel_slash("context") == "/context"

    def test_grok_has_no_diff_support(self):
        # Grok renders edit diffs colour-only (no ± gutter) — /diff no-ops.
        assert GROK.edit_tool_names == frozenset()
        assert GROK.diff_header_re is None


class TestAvailabilityGating:
    """pickable_runtimes offers only installed CLIs — a fresh install without
    codex must never see a Codex tab whose "new session" types a missing
    command into the pane (dead window, no explanation)."""

    def _patch_which(self, monkeypatch, present: set[str]):
        import shutil as _shutil

        import kikubot.runtimes as rt

        monkeypatch.setattr(
            _shutil, "which", lambda cmd: f"/usr/bin/{cmd}" if cmd in present else None
        )
        # Stub the login-shell fallback: the real probe would find the host's
        # actual CLIs and defeat the availability-gating assertions below.
        monkeypatch.setattr(rt, "_login_shell_which", lambda b: None)

    def _patch_cfg(
        self, monkeypatch, default="claude", glm_settings=None, kimi_settings=None
    ):
        from pathlib import Path
        from unittest.mock import MagicMock

        import kikubot.runtimes as rt

        monkeypatch.setattr(
            rt,
            "config",
            MagicMock(
                claude_command="claude",
                codex_command="codex",
                grok_command="grok",
                glm_settings_path=glm_settings or Path("/nonexistent/glm.json"),
                kimi_settings_path=kimi_settings or Path("/nonexistent/kimi.json"),
                default_runtime=default,
            ),
        )

    def test_both_installed_both_pickable(self, monkeypatch):
        from kikubot.runtimes import pickable_runtimes

        self._patch_cfg(monkeypatch)
        self._patch_which(monkeypatch, {"claude", "codex"})
        assert pickable_runtimes() == [CLAUDE, CODEX]

    def test_all_three_installed_all_pickable(self, monkeypatch):
        from kikubot.runtimes import pickable_runtimes

        self._patch_cfg(monkeypatch)
        self._patch_which(monkeypatch, {"claude", "codex", "grok"})
        assert pickable_runtimes() == [CLAUDE, CODEX, GROK]

    def test_glm_tab_needs_its_settings_file(self, monkeypatch, tmp_path):
        # GLM is the claude binary + a z.ai settings file: both must exist.
        from kikubot.runtimes import pickable_runtimes

        self._patch_which(monkeypatch, {"claude"})
        self._patch_cfg(monkeypatch)
        assert pickable_runtimes() == [CLAUDE]
        settings = tmp_path / "glm-settings.json"
        settings.write_text("{}")
        self._patch_cfg(monkeypatch, glm_settings=settings)
        assert pickable_runtimes() == [CLAUDE, GLM]
        self._patch_which(monkeypatch, set())
        assert GLM.is_available() is False

    def test_kimi_tab_needs_its_settings_file(self, monkeypatch, tmp_path):
        # Kimi = the claude binary + a Moonshot settings file, after GLM.
        from kikubot.runtimes import pickable_runtimes

        self._patch_which(monkeypatch, {"claude"})
        glm = tmp_path / "glm-settings.json"
        glm.write_text("{}")
        kimi = tmp_path / "kimi-settings.json"
        kimi.write_text("{}")
        self._patch_cfg(monkeypatch, kimi_settings=kimi)
        assert pickable_runtimes() == [CLAUDE, KIMI]
        self._patch_cfg(monkeypatch, glm_settings=glm, kimi_settings=kimi)
        assert pickable_runtimes() == [CLAUDE, GLM, KIMI]
        self._patch_which(monkeypatch, set())
        assert KIMI.is_available() is False

    def test_missing_codex_hides_its_tab(self, monkeypatch):
        from kikubot.runtimes import pickable_runtimes

        self._patch_cfg(monkeypatch)
        self._patch_which(monkeypatch, {"claude"})
        assert pickable_runtimes() == [CLAUDE]

    def test_nothing_installed_falls_back_to_claude(self, monkeypatch):
        # The picker must never be empty; main.py already warns at boot.
        from kikubot.runtimes import pickable_runtimes

        self._patch_cfg(monkeypatch)
        self._patch_which(monkeypatch, set())
        assert pickable_runtimes() == [CLAUDE]

    def test_availability_uses_first_token_of_command(self, monkeypatch):
        # CLAUDE_COMMAND may carry flags — only the binary is probed.
        from unittest.mock import MagicMock

        import kikubot.runtimes as rt

        monkeypatch.setattr(
            rt,
            "config",
            MagicMock(claude_command="claude --dangerously-skip-permissions"),
        )
        self._patch_which(monkeypatch, {"claude"})
        assert CLAUDE.is_available() is True

    def test_default_runtime_honors_config(self, monkeypatch):
        from kikubot.runtimes import default_runtime

        self._patch_cfg(monkeypatch, default="codex")
        self._patch_which(monkeypatch, {"claude", "codex"})
        assert default_runtime() is CODEX

    def test_default_runtime_degrades_when_uninstalled(self, monkeypatch):
        # KIKUBOT_DEFAULT_RUNTIME=codex on a host without codex must not
        # produce windows that can't launch.
        from kikubot.runtimes import default_runtime

        self._patch_cfg(monkeypatch, default="codex")
        self._patch_which(monkeypatch, {"claude"})
        assert default_runtime() is CLAUDE

    def test_default_runtime_unknown_name_is_claude(self, monkeypatch):
        from kikubot.runtimes import default_runtime

        self._patch_cfg(monkeypatch, default="gemini-cli")
        self._patch_which(monkeypatch, {"claude", "codex"})
        assert default_runtime() is CLAUDE


class TestCliVersion:
    """Self-update canary probe: first line of `<cli> --version`, None on any
    failure (a broken probe must never break the poll loop)."""

    def _patch_cmd(self, monkeypatch, command: str):
        from unittest.mock import MagicMock

        import kikubot.runtimes as rt

        monkeypatch.setattr(rt, "config", MagicMock(codex_command=command))

    @pytest.mark.asyncio
    async def test_reads_first_version_line(self, tmp_path, monkeypatch):
        fake = tmp_path / "fake-cli"
        fake.write_text('#!/bin/sh\necho "fake-cli 1.2.3"\necho "extra line"\n')
        fake.chmod(0o755)
        self._patch_cmd(monkeypatch, str(fake))
        assert await CODEX.cli_version() == "fake-cli 1.2.3"

    @pytest.mark.asyncio
    async def test_missing_binary_returns_none(self, tmp_path, monkeypatch):
        self._patch_cmd(monkeypatch, str(tmp_path / "does-not-exist"))
        assert await CODEX.cli_version() is None


class TestModelMenu:
    """The CLI's own `/model` menu, asked over its control channel."""

    ANSWER = json.dumps(
        {
            "type": "control_response",
            "response": {
                "subtype": "success",
                "response": {
                    "models": [
                        {"value": "default", "displayName": "Default"},
                        {
                            "value": "opus",
                            "displayName": "Opus 5.6",
                            "resolvedModel": "claude-opus-5-6",
                        },
                        {
                            "value": "claude-opus-5-5",
                            "displayName": "Opus 5.5",
                            "overflow": True,
                        },
                    ]
                },
            },
        }
    )
    MENU = (
        ModelOption("opus", "Opus 5.6", "claude-opus-5-6"),
        ModelOption("claude-opus-5-5", "Opus 5.5", "claude-opus-5-5", older=True),
    )

    def test_reads_the_answer_among_other_lines(self):
        assert (
            parse_model_menu(f'junk\n[]\n{{"type": "x"}}\n{self.ANSWER}') == self.MENU
        )

    def test_an_unknown_shape_is_no_menu(self):
        assert parse_model_menu('{"type": "control_response", "response": {}}') == ()

    async def test_asks_without_a_prompt_or_the_users_settings(
        self, tmp_path, monkeypatch
    ):
        # Loaded settings would run the SessionStart hook in the bot's pane.
        import kikubot.runtimes as rt

        (tmp_path / "answer").write_text(self.ANSWER + "\n")
        fake = tmp_path / "claude"
        fake.write_text(
            f'#!/bin/sh\nprintf "[%s]" "$@" > {tmp_path}/args\n'
            f"cat > {tmp_path}/stdin\ncat {tmp_path}/answer\n"
        )
        fake.chmod(0o755)
        monkeypatch.setattr(
            rt, "config", SimpleNamespace(claude_command=str(fake), config_dir=tmp_path)
        )
        assert await CLAUDE.list_models() == self.MENU
        assert "[--setting-sources][]" in (tmp_path / "args").read_text()
        [sent] = (tmp_path / "stdin").read_text().splitlines()
        assert json.loads(sent)["request"] == {"subtype": "initialize"}

    async def test_no_menu_without_the_cli_or_for_another_provider(self, monkeypatch):
        monkeypatch.setattr(CLAUDE, "cli_binary", lambda: None)
        assert await CLAUDE.list_models() == ()
        assert await GLM.list_models() == ()


def _write_rollout(root, sid, cwd, *, ts="2026-07-15T10-00-00", turns=("hi",)):
    """Write a minimal codex rollout file under root and return its path."""
    day = root / "2026" / "07" / "15"
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-{ts}-{sid}.jsonl"
    lines = [{"type": "session_meta", "payload": {"session_id": sid, "cwd": cwd}}]
    for t in turns:
        lines.append(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": t}],
                },
            }
        )
    path.write_text("\n".join(json.dumps(x) for x in lines))
    return path


class TestCodexListSessions:
    """CodexRuntime.list_sessions enumerates rollouts by matching
    session_meta.cwd — the codex analogue of Claude's per-directory glob, so the
    picker's Codex tab shows resumable codex sessions for the folder."""

    @pytest.fixture(autouse=True)
    def _isolate_cache(self):
        # CODEX is a module singleton; clear its per-path caches so tmp paths
        # from a prior test don't leak.
        CODEX._meta_cwd.clear()
        CODEX._last_rollout.clear()
        yield
        CODEX._meta_cwd.clear()
        CODEX._last_rollout.clear()

    def _patch_root(self, monkeypatch, root):
        from unittest.mock import MagicMock

        import kikubot.runtimes as rt

        monkeypatch.setattr(
            rt, "config", MagicMock(codex_command="codex", codex_sessions_path=root)
        )

    @pytest.mark.asyncio
    async def test_lists_only_matching_cwd_newest_first(self, tmp_path, monkeypatch):
        root = tmp_path / "sessions"
        _write_rollout(
            root,
            "019f0000-0000-7000-8000-000000000001",
            "/home/user/project",
            ts="2026-07-15T09-00-00",
            turns=["old task"],
        )
        _write_rollout(
            root,
            "019f0000-0000-7000-8000-000000000002",
            "/home/user/project",
            ts="2026-07-15T11-00-00",
            turns=["new task", "more"],
        )
        _write_rollout(
            root,
            "019f0000-0000-7000-8000-000000000003",
            "/home/user/other",  # different cwd → excluded
            turns=["elsewhere"],
        )
        self._patch_root(monkeypatch, root)

        sessions = await CODEX.list_sessions(None, "/home/user/project")
        assert [s.session_id[-1] for s in sessions] == ["2", "1"]  # newest first
        assert sessions[0].summary == "new task"
        assert sessions[0].message_count == 2

    @pytest.mark.asyncio
    async def test_missing_root_returns_empty(self, tmp_path, monkeypatch):
        self._patch_root(monkeypatch, tmp_path / "does-not-exist")
        assert await CODEX.list_sessions(None, "/home/user/project") == []

    @pytest.mark.asyncio
    async def test_header_only_rollout_skipped(self, tmp_path, monkeypatch):
        root = tmp_path / "sessions"
        # No real turns → count 0 → not listed.
        _write_rollout(root, "019f0000-0000-7000-8000-000000000009", "/w", turns=[])
        self._patch_root(monkeypatch, root)
        assert await CODEX.list_sessions(None, "/w") == []

    def test_claude_delegates_to_session_manager(self):
        """Claude's list_sessions reuses SessionManager.list_sessions_for_directory."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        sm = MagicMock()
        sm.list_sessions_for_directory = AsyncMock(return_value=["sentinel"])
        out = asyncio.run(CLAUDE.list_sessions(sm, "/some/dir"))
        assert out == ["sentinel"]
        sm.list_sessions_for_directory.assert_awaited_once_with("/some/dir")


class TestStickyRolloutResolution:
    """The per-tick rollout scan is capped; a quiet window whose rollout fell
    out of the newest-N prefix must keep tracking via the last-resolved path
    instead of silently going dark."""

    @pytest.fixture(autouse=True)
    def _isolate_cache(self):
        CODEX._meta_cwd.clear()
        CODEX._last_rollout.clear()
        yield
        CODEX._meta_cwd.clear()
        CODEX._last_rollout.clear()

    def _patch_root(self, monkeypatch, root):
        from unittest.mock import MagicMock

        import kikubot.runtimes as rt

        monkeypatch.setattr(
            rt, "config", MagicMock(codex_command="codex", codex_sessions_path=root)
        )

    def test_scan_miss_falls_back_to_last_resolved(self, tmp_path, monkeypatch):
        import kikubot.runtimes as rt

        root = tmp_path / "sessions"
        path = _write_rollout(
            root, "019f0000-0000-7000-8000-000000000001", "/home/user/project"
        )
        self._patch_root(monkeypatch, root)
        assert CODEX._resolve_rollout("/home/user/project") == path  # populates cache

        # Simulate the rollout dropping out of the scanned prefix.
        monkeypatch.setattr(rt, "_CODEX_SCAN_CAP", 0)
        assert CODEX._resolve_rollout("/home/user/project") == path  # sticky

    def test_sticky_ignores_deleted_file(self, tmp_path, monkeypatch):
        import kikubot.runtimes as rt

        root = tmp_path / "sessions"
        path = _write_rollout(
            root, "019f0000-0000-7000-8000-000000000002", "/home/user/project"
        )
        self._patch_root(monkeypatch, root)
        assert CODEX._resolve_rollout("/home/user/project") == path
        path.unlink()
        monkeypatch.setattr(rt, "_CODEX_SCAN_CAP", 0)
        assert CODEX._resolve_rollout("/home/user/project") is None


def _write_grok_session(
    root,
    cwd,
    sid,
    *,
    turns=("hi",),
    title="",
    mtime=None,
    group_name=None,
):
    """Write a minimal grok session dir under root and return it.

    ``group_name`` overrides the URL-encoded group directory name (for the
    slug+hash ``.cwd`` variant)."""
    import os
    import urllib.parse

    group = root / (group_name or urllib.parse.quote(cwd, safe=""))
    if group_name:
        group.mkdir(parents=True, exist_ok=True)
        (group / ".cwd").write_text(cwd + "\n")
    sdir = group / sid
    sdir.mkdir(parents=True, exist_ok=True)
    lines = []
    for t in turns:
        lines.append(
            {
                "timestamp": 1700000000,
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "user_message_chunk",
                        "content": {"type": "text", "text": t},
                    },
                },
            }
        )
        lines.append(
            {
                "timestamp": 1700000001,
                "method": "_x.ai/session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "turn_completed"},
                },
            }
        )
    updates = sdir / "updates.jsonl"
    updates.write_text("\n".join(json.dumps(x) for x in lines))
    if title:
        (sdir / "summary.json").write_text(json.dumps({"generated_title": title}))
    if mtime is not None:
        os.utime(updates, (mtime, mtime))
    return sdir


class TestGrokSessionResolution:
    """GrokRuntime resolves a window's session by cwd: the group directory is
    matched by DECODING its name (or its .cwd file), the live session comes
    from active_sessions.json, and the newest updates.jsonl is the fallback."""

    _CWD = "/home/user/project"

    @pytest.fixture(autouse=True)
    def _isolate_cache(self):
        GROK._last_session_dir.clear()
        yield
        GROK._last_session_dir.clear()

    def _patch_root(self, monkeypatch, root):
        from unittest.mock import MagicMock

        import kikubot.runtimes as rt

        monkeypatch.setattr(
            rt,
            "config",
            MagicMock(grok_command="grok", grok_sessions_path=root),
        )
        return root

    def _write_active(self, root, entries):
        (root.parent / "active_sessions.json").write_text(json.dumps(entries))

    def test_resolves_newest_by_mtime(self, tmp_path, monkeypatch):
        root = tmp_path / "grok" / "sessions"
        _write_grok_session(
            root, self._CWD, "019f0000-0000-7000-8000-000000000001", mtime=1000
        )
        new = _write_grok_session(
            root, self._CWD, "019f0000-0000-7000-8000-000000000002", mtime=2000
        )
        self._patch_root(monkeypatch, root)
        assert GROK._resolve_session_dir(self._CWD) == new

    def test_active_sessions_registry_wins_over_mtime(self, tmp_path, monkeypatch):
        # The registry names the LIVE session — even when another session dir
        # in the group was written more recently (e.g. an /export touched it).
        root = tmp_path / "grok" / "sessions"
        live = _write_grok_session(
            root, self._CWD, "019f0000-0000-7000-8000-000000000001", mtime=1000
        )
        _write_grok_session(
            root, self._CWD, "019f0000-0000-7000-8000-000000000002", mtime=2000
        )
        self._patch_root(monkeypatch, root)
        import os as _os

        self._write_active(
            root,
            [
                {
                    "session_id": "019f0000-0000-7000-8000-000000000001",
                    "pid": _os.getpid(),  # must be a LIVE pid — dead rows are filtered
                    "cwd": self._CWD,
                    "opened_at": "2026-07-15T10:00:00Z",
                }
            ],
        )
        assert GROK._resolve_session_dir(self._CWD) == live

    def test_dead_pid_registry_row_ignored(self, tmp_path, monkeypatch):
        # An uncleanly-killed grok leaves its registry row; a dead row must not
        # outrank the on-disk newest session (it points at a dead transcript).
        root = tmp_path / "grok" / "sessions"
        _write_grok_session(
            root, self._CWD, "019f0000-0000-7000-8000-000000000001", mtime=1000
        )
        newest = _write_grok_session(
            root, self._CWD, "019f0000-0000-7000-8000-000000000002", mtime=2000
        )
        self._patch_root(monkeypatch, root)
        self._write_active(
            root,
            [
                {
                    "session_id": "019f0000-0000-7000-8000-000000000001",
                    "pid": 2**22 + 1,  # beyond default pid_max — never alive
                    "cwd": self._CWD,
                    "opened_at": "2026-07-15T10:00:00Z",
                }
            ],
        )
        assert GROK._resolve_session_dir(self._CWD) == newest

    def test_cwd_file_group_variant(self, tmp_path, monkeypatch):
        # Over-long cwds get a slug+hash group dir with the path in .cwd.
        root = tmp_path / "grok" / "sessions"
        sdir = _write_grok_session(
            root,
            self._CWD,
            "019f0000-0000-7000-8000-000000000003",
            group_name="project-abc123hash",
        )
        self._patch_root(monkeypatch, root)
        assert GROK._resolve_session_dir(self._CWD) == sdir

    def test_sticky_survives_root_going_missing(self, tmp_path, monkeypatch):
        # The last-resolved dir keeps a window tracking if the group lookup
        # transiently fails (root unreadable / registry rewrite race).
        root = tmp_path / "grok" / "sessions"
        sdir = _write_grok_session(
            root, self._CWD, "019f0000-0000-7000-8000-000000000004"
        )
        self._patch_root(monkeypatch, root)
        assert GROK._resolve_session_dir(self._CWD) == sdir
        self._patch_root(monkeypatch, tmp_path / "does-not-exist")
        assert GROK._resolve_session_dir(self._CWD) == sdir

    def test_unknown_cwd_returns_none(self, tmp_path, monkeypatch):
        self._patch_root(monkeypatch, tmp_path / "grok" / "sessions")
        assert GROK._resolve_session_dir("/nowhere") is None

    def test_symlinked_cwd_matches_canonical_group(self, tmp_path, monkeypatch):
        # The window's cwd is a SYMLINK (an agent dir pointing into a mount)
        # while grok records the realpath — a literal compare left the topic
        # dark. Resolution must match via realpath.
        real = tmp_path / "mnt" / "agentdir"
        real.mkdir(parents=True)
        link = tmp_path / "agentdir-link"
        link.symlink_to(real)
        root = tmp_path / "grok" / "sessions"
        sdir = _write_grok_session(
            root, str(real), "019f0000-0000-7000-8000-000000000007"
        )
        self._patch_root(monkeypatch, root)
        assert GROK._resolve_session_dir(str(link)) == sdir

    @pytest.mark.asyncio
    async def test_list_sessions_newest_first_with_titles(self, tmp_path, monkeypatch):
        root = tmp_path / "grok" / "sessions"
        _write_grok_session(
            root,
            self._CWD,
            "019f0000-0000-7000-8000-000000000001",
            turns=["old task"],
            mtime=1000,
        )
        _write_grok_session(
            root,
            self._CWD,
            "019f0000-0000-7000-8000-000000000002",
            turns=["new task", "more"],
            title="Grok Titled It",
            mtime=2000,
        )
        # Group-level non-session file (grok keeps prompt_history.jsonl there).
        import urllib.parse

        group = root / urllib.parse.quote(self._CWD, safe="")
        (group / "prompt_history.jsonl").write_text("{}\n")
        self._patch_root(monkeypatch, root)

        sessions = await GROK.list_sessions(None, self._CWD)
        assert [s.session_id[-1] for s in sessions] == ["2", "1"]  # newest first
        assert sessions[0].summary == "Grok Titled It"  # summary.json title wins
        assert sessions[0].message_count == 2
        assert sessions[1].summary == "old task"  # first-user-line fallback

    @pytest.mark.asyncio
    async def test_list_sessions_skips_empty_session(self, tmp_path, monkeypatch):
        root = tmp_path / "grok" / "sessions"
        _write_grok_session(
            root, self._CWD, "019f0000-0000-7000-8000-000000000005", turns=[]
        )
        self._patch_root(monkeypatch, root)
        assert await GROK.list_sessions(None, self._CWD) == []

    @pytest.mark.asyncio
    async def test_history_transcript_resolves_by_window_cwd(
        self, tmp_path, monkeypatch
    ):
        from unittest.mock import MagicMock

        root = tmp_path / "grok" / "sessions"
        sdir = _write_grok_session(
            root, self._CWD, "019f0000-0000-7000-8000-000000000006"
        )
        self._patch_root(monkeypatch, root)
        sm = MagicMock()
        sm.get_window_state.return_value = MagicMock(cwd=self._CWD)
        assert await GROK.history_transcript(sm, "@7") == sdir / "updates.jsonl"


class TestHistoryTranscript:
    """get_recent_messages resolves the transcript through the runtime — a
    codex window's history comes from its rollout, not the (never-existing)
    Claude projects JSONL."""

    @pytest.fixture(autouse=True)
    def _isolate_cache(self):
        CODEX._meta_cwd.clear()
        CODEX._last_rollout.clear()
        yield
        CODEX._meta_cwd.clear()
        CODEX._last_rollout.clear()

    @pytest.mark.asyncio
    async def test_codex_resolves_rollout_by_window_cwd(self, tmp_path, monkeypatch):
        from unittest.mock import MagicMock

        import kikubot.runtimes as rt

        root = tmp_path / "sessions"
        path = _write_rollout(
            root, "019f0000-0000-7000-8000-000000000003", "/home/user/project"
        )
        monkeypatch.setattr(
            rt, "config", MagicMock(codex_command="codex", codex_sessions_path=root)
        )
        sm = MagicMock()
        sm.get_window_state.return_value = MagicMock(cwd="/home/user/project")
        assert await CODEX.history_transcript(sm, "@5") == path

    @pytest.mark.asyncio
    async def test_codex_without_cwd_returns_none(self):
        from unittest.mock import MagicMock

        sm = MagicMock()
        sm.get_window_state.return_value = MagicMock(cwd="")
        assert await CODEX.history_transcript(sm, "@5") is None

    @pytest.mark.asyncio
    async def test_claude_delegates_to_session_resolution(self):
        from unittest.mock import AsyncMock, MagicMock

        sm = MagicMock()
        sm.resolve_session_for_window = AsyncMock(
            return_value=MagicMock(file_path="/tmp/x.jsonl")
        )
        from pathlib import Path as _P

        assert await CLAUDE.history_transcript(sm, "@1") == _P("/tmp/x.jsonl")


class TestLatestUsage:
    """What each runtime's transcript says for the agent status card."""

    def test_claude_tokens_and_model(self):
        from kikubot.runtimes import CLAUDE

        entries = [
            {
                "type": "assistant",
                "message": {
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 10, "cache_read_input_tokens": 990},
                },
            }
        ]
        usage = CLAUDE.latest_usage(entries)
        assert usage is not None
        assert (usage.context_tokens, usage.model) == (1000, "claude-opus-5-5")

    def test_codex_token_count_and_limits(self):
        from kikubot.runtimes import CODEX

        entries = [
            {"type": "turn_context", "payload": {"model": "gpt-5.5"}},
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"total_tokens": 19695},
                        "model_context_window": 258400,
                    },
                    "rate_limits": {
                        "primary": {
                            "used_percent": 1.0,
                            "window_minutes": 300,
                            "resets_at": 1779371071,
                        },
                        "secondary": {
                            "used_percent": 0.0,
                            "window_minutes": 10080,
                            "resets_at": 1779907358,
                        },
                    },
                },
            },
        ]
        usage = CODEX.latest_usage(entries)
        assert usage is not None
        assert (usage.context_tokens, usage.context_window, usage.model) == (
            19695,
            258400,
            "gpt-5.5",
        )
        assert [(lim.id, lim.pct_used) for lim in usage.limits] == [
            ("5h", 1.0),
            ("7d", 0.0),
        ]

    def test_nothing_reported(self):
        from kikubot.runtimes import CODEX

        assert CODEX.latest_usage([{"type": "response_item", "payload": {}}]) is None


class TestStatuslineLaunch:
    def test_flag_on_adds_the_tap_settings(self, monkeypatch):
        from pathlib import Path
        from unittest.mock import MagicMock

        import kikubot.agent_status as ast
        import kikubot.runtimes as rt
        from kikubot.runtimes import CLAUDE, GLM

        monkeypatch.setattr(
            rt,
            "config",
            MagicMock(
                claude_command="claude",
                usage_limits_enabled=True,
                glm_settings_path=Path("/cfg/glm.json"),
                kimi_settings_path=Path("/cfg/kimi.json"),
            ),
        )
        seen: list[bool] = []

        def write(*, statusline: bool) -> Path:
            seen.append(statusline)
            return Path("/k/agent-settings.json")

        monkeypatch.setattr(ast, "write_agent_settings", write)
        assert CLAUDE.launch_command("proj") == (
            "claude --settings /k/agent-settings.json --name proj"
        )
        assert seen == [True]
        # GLM keeps its own --settings (z.ai env) and no Claude limits.
        assert (
            GLM.launch_command("proj") == "claude --settings /cfg/glm.json --name proj"
        )
        assert (
            KIMI.launch_command("proj")
            == "claude --settings /cfg/kimi.json --name proj"
        )


class TestTurnSignals:
    """What the turn tracker (turn_state.py) gets from each runtime."""

    def test_codex_turn_events_from_its_rollout(self):
        from kikubot.runtimes import get_runtime

        entries = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "a"}},
            {"type": "event_msg", "payload": {"type": "token_count"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "a"}},
            {"type": "response_item", "payload": {"type": "message"}},
        ]
        assert get_runtime("codex").turn_events(entries) == [
            ("open", "a"),
            ("close", "a"),
        ]
        assert get_runtime("claude").turn_events(entries) == []

    def test_claude_reports_a_turn_ending_api_error_until_a_reply(self):
        from kikubot.runtimes import get_runtime

        rt = get_runtime("claude")
        error = {
            "type": "assistant",
            "isApiErrorMessage": True,
            "message": {
                "model": "<synthetic>",
                "content": [
                    {"type": "text", "text": "Please run /login · API Error: 401"}
                ],
            },
        }
        reply = {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "Done."}]},
        }
        usage = rt.latest_usage([error])
        assert (
            usage is not None
            and usage.api_error == "Please run /login · API Error: 401"
        )
        usage = rt.latest_usage([error, reply])
        assert usage is not None and usage.api_error == ""
