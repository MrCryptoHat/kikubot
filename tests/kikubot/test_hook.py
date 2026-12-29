"""Tests for Claude Code session tracking hook."""

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

import kikubot.hook as hook
from kikubot.hook import (
    _UUID_RE,
    _count_claude_ancestors,
    _is_hook_installed,
    hook_main,
)


class TestUuidRegex:
    @pytest.mark.parametrize(
        "value",
        [
            "550e8400-e29b-41d4-a716-446655440000",
            "00000000-0000-0000-0000-000000000000",
            "abcdef01-2345-6789-abcd-ef0123456789",
        ],
        ids=["standard", "all-zeros", "all-hex"],
    )
    def test_valid_uuid_matches(self, value: str) -> None:
        assert _UUID_RE.match(value) is not None

    @pytest.mark.parametrize(
        "value",
        [
            "not-a-uuid",
            "550e8400-e29b-41d4-a716",
            "550e8400-e29b-41d4-a716-44665544000g",
            "",
        ],
        ids=["gibberish", "truncated", "invalid-hex-char", "empty"],
    )
    def test_invalid_uuid_no_match(self, value: str) -> None:
        assert _UUID_RE.match(value) is None


class TestIsHookInstalled:
    def test_hook_present(self) -> None:
        settings = {
            "hooks": {
                "SessionStart": [
                    {
                        "hooks": [
                            {"type": "command", "command": "kikubot hook", "timeout": 5}
                        ]
                    }
                ]
            }
        }
        assert _is_hook_installed(settings) is True

    def test_no_hooks_key(self) -> None:
        assert _is_hook_installed({}) is False

    def test_different_hook_command(self) -> None:
        settings = {
            "hooks": {
                "SessionStart": [
                    {"hooks": [{"type": "command", "command": "other-tool hook"}]}
                ]
            }
        }
        assert _is_hook_installed(settings) is False

    def test_full_path_matches(self) -> None:
        settings = {
            "hooks": {
                "SessionStart": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": "/usr/bin/kikubot hook",
                                "timeout": 5,
                            }
                        ]
                    }
                ]
            }
        }
        assert _is_hook_installed(settings) is True


class TestHookInstalledInSettings:
    """The file-reading wrapper used by the boot/bind-time first-run check."""

    def test_missing_file_is_not_installed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        assert hook.hook_installed_in_settings() is False

    def test_invalid_json_is_not_installed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        f = tmp_path / "settings.json"
        f.write_text("{not json")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        assert hook.hook_installed_in_settings() is False

    def test_non_dict_json_is_not_installed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        f = tmp_path / "settings.json"
        f.write_text('["a list"]')
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        assert hook.hook_installed_in_settings() is False

    @staticmethod
    def _write_settings(tmp_path: Path, command: str) -> Path:
        f = tmp_path / "settings.json"
        f.write_text(
            json.dumps(
                {
                    "hooks": {
                        "SessionStart": [
                            {"hooks": [{"type": "command", "command": command}]}
                        ]
                    }
                }
            )
        )
        return f

    def test_installed_hook_detected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        exe = tmp_path / "bin" / "kikubot"
        exe.parent.mkdir()
        exe.write_text("#!/bin/sh\n")
        self._write_settings(tmp_path, f"{exe} hook")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        assert hook.hook_installed_in_settings() is True

    def test_stale_executable_path_counts_as_not_installed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # The recorded venv path died (repo renamed/moved) — the hook is
        # present in settings but can never run; must NOT count as installed.
        self._write_settings(tmp_path, f"{tmp_path}/gone/.venv/bin/kikubot hook")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        assert hook.hook_installed_in_settings() is False

    def test_bare_name_resolves_via_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._write_settings(tmp_path, "kikubot hook")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(hook.shutil, "which", lambda _name: "/usr/bin/kikubot")
        assert hook.hook_installed_in_settings() is True
        monkeypatch.setattr(hook.shutil, "which", lambda _name: None)
        assert hook.hook_installed_in_settings() is False


class TestInstallHookRepair:
    def test_stale_path_is_repaired_in_place(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        f = TestHookInstalledInSettings._write_settings(
            tmp_path, "/old/gone/.venv/bin/kikubot hook"
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(hook, "_find_kikubot_path", lambda: "/new/venv/bin/kikubot")
        assert hook._install_hook() == 0
        saved = json.loads(f.read_text())
        commands = [
            h["command"]
            for entry in saved["hooks"]["SessionStart"]
            for h in entry["hooks"]
        ]
        assert commands == ["/new/venv/bin/kikubot hook"]

    def test_healthy_install_untouched(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        exe = tmp_path / "bin" / "kikubot"
        exe.parent.mkdir()
        exe.write_text("#!/bin/sh\n")
        f = TestHookInstalledInSettings._write_settings(tmp_path, f"{exe} hook")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        before = f.read_text()
        assert hook._install_hook() == 0
        assert f.read_text() == before

    def test_short_timeout_of_an_older_install_is_raised(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A 5 s timeout cancelled a hook slowed by load, and its output — the
        session's brief and the topic's /role — never reached the session."""
        exe = tmp_path / "bin" / "kikubot"
        exe.parent.mkdir()
        exe.write_text("#!/bin/sh\n")
        f = tmp_path / "settings.json"
        f.write_text(
            json.dumps(
                {
                    "hooks": {
                        "SessionStart": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": f"{exe} hook",
                                        "timeout": 5,
                                    }
                                ]
                            }
                        ]
                    }
                }
            )
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        assert hook._install_hook() == 0
        (entry,) = json.loads(f.read_text())["hooks"]["SessionStart"][0]["hooks"]
        assert entry == {
            "type": "command",
            "command": f"{exe} hook",
            "timeout": hook.SESSION_START_HOOK_TIMEOUT,
        }

    def test_fresh_install_gets_the_long_timeout(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(hook, "_find_kikubot_path", lambda: "/venv/bin/kikubot")
        assert hook._install_hook() == 0
        saved = json.loads((tmp_path / "settings.json").read_text())
        (entry,) = saved["hooks"]["SessionStart"][0]["hooks"]
        assert entry["timeout"] == hook.SESSION_START_HOOK_TIMEOUT


class TestUninstallHook:
    def test_removes_entry_and_preserves_other_hooks(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        f = tmp_path / "settings.json"
        f.write_text(
            json.dumps(
                {
                    "permissions": {"allow": ["Bash(ls:*)"]},
                    "hooks": {
                        "SessionStart": [
                            {"hooks": [{"type": "command", "command": "kikubot hook"}]},
                            {"hooks": [{"type": "command", "command": "other-tool"}]},
                        ],
                        "PostToolUse": [{"hooks": []}],
                    },
                }
            )
        )
        assert hook._uninstall_hook() == 0
        saved = json.loads(f.read_text())
        # kikubot entry gone, unrelated hook and other settings intact
        commands = [
            h["command"]
            for entry in saved["hooks"]["SessionStart"]
            for h in entry["hooks"]
        ]
        assert commands == ["other-tool"]
        assert saved["permissions"] == {"allow": ["Bash(ls:*)"]}
        assert "PostToolUse" in saved["hooks"]

    def test_missing_file_is_noop_success(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        assert hook._uninstall_hook() == 0

    def test_not_installed_is_noop_success(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        (tmp_path / "settings.json").write_text(json.dumps({"hooks": {}}))
        assert hook._uninstall_hook() == 0

    def test_install_then_uninstall_roundtrip_leaves_clean_settings(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(hook, "_find_kikubot_path", lambda: "/venv/bin/kikubot")
        assert hook._install_hook() == 0
        assert hook._uninstall_hook() == 0
        saved = json.loads((tmp_path / "settings.json").read_text())
        assert saved == {}


class TestClaudeSettingsFileResolution:
    def test_default_is_home_claude(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        assert hook._claude_settings_file() == Path.home() / ".claude" / "settings.json"

    def test_honours_claude_config_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "variant"))
        assert hook._claude_settings_file() == tmp_path / "variant" / "settings.json"

    def test_expands_tilde(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "~/claude-variant")
        assert (
            hook._claude_settings_file()
            == Path.home() / "claude-variant" / "settings.json"
        )


class TestSpacePathQuoting:
    """Paths with spaces (macOS «My Projects», iCloud dirs) must be quoted —
    unquoted they split at the space in the shell and the hook silently dies."""

    def test_install_quotes_path_with_space(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import shlex

        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        exe = tmp_path / "My Projects" / "bin" / "kikubot"
        exe.parent.mkdir(parents=True)
        exe.write_text("#!/bin/sh\n")
        monkeypatch.setattr(hook, "_find_kikubot_path", lambda: str(exe))
        assert hook._install_hook() == 0
        saved = json.loads((tmp_path / "settings.json").read_text())
        commands = [
            h["command"]
            for entry in saved["hooks"]["SessionStart"]
            for h in entry["hooks"]
        ]
        assert commands == [f"{shlex.quote(str(exe))} hook"]
        # The quoted form must be recognised as installed and runnable.
        assert hook.hook_installed_in_settings() is True

    def test_legacy_unquoted_space_path_is_repaired_in_place(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import shlex

        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        exe = tmp_path / "Old Projects" / "kikubot"
        exe.parent.mkdir()
        exe.write_text("#!/bin/sh\n")
        # A pre-fix install wrote the path unquoted: broken at runtime even
        # though the executable exists — must NOT count as installed…
        TestHookInstalledInSettings._write_settings(tmp_path, f"{exe} hook")
        assert hook.hook_installed_in_settings() is False
        # …and --install must repair the entry in place, not stack a second.
        monkeypatch.setattr(hook, "_find_kikubot_path", lambda: str(exe))
        assert hook._install_hook() == 0
        saved = json.loads((tmp_path / "settings.json").read_text())
        commands = [
            h["command"]
            for entry in saved["hooks"]["SessionStart"]
            for h in entry["hooks"]
        ]
        assert commands == [f"{shlex.quote(str(exe))} hook"]
        assert hook.hook_installed_in_settings() is True


def _fake_proc(tmp_path: Path, chain: list[tuple[int, str, int]]) -> Path:
    """Build a minimal fake /proc from (pid, comm, ppid) triples.

    Returns the proc root. Each /proc/<pid>/stat mimics the real layout
    ("<pid> (<comm>) <state> <ppid> …") closely enough for the parser.
    """
    root = tmp_path / "proc"
    for pid, comm, ppid in chain:
        d = root / str(pid)
        d.mkdir(parents=True)
        (d / "stat").write_text(f"{pid} ({comm}) S {ppid} 0 0 0 -1 0 0 0\n")
    return root


class TestCountClaudeAncestors:
    def test_no_proc_falls_back_to_ps(self, tmp_path: Path, monkeypatch) -> None:
        # macOS/BSD have no /proc. Before the fallback the guard returned None
        # there — silently OFF on the one platform whose users can't tell.
        chain = {300: ("kikubot", 299), 299: ("sh", 250), 250: ("claude", 1)}
        monkeypatch.setattr(hook, "_ps_parent", lambda pid: chain.get(pid))
        assert _count_claude_ancestors(tmp_path / "nope", start_pid=300) == 1

    def test_no_proc_and_no_ps_returns_none(self, tmp_path: Path, monkeypatch) -> None:
        # Nothing readable at all → "unknown", NOT 0: a 0 reads as "not
        # nested" and would let a nested claude clobber the session map.
        monkeypatch.setattr(hook, "_ps_parent", lambda pid: None)
        assert _count_claude_ancestors(tmp_path / "nope", start_pid=300) is None

    def test_version_named_binary_counts(self, tmp_path: Path, monkeypatch) -> None:
        # Native installer: the process name is the RESOLVED binary, i.e. the
        # version. Matching only "claude" counted 0 and disabled the guard.
        monkeypatch.setattr(
            hook, "_claude_process_names", lambda: {"claude", "2.1.233"}
        )
        root = _fake_proc(
            tmp_path,
            [
                (100, "kikubot", 99),
                (99, "sh", 50),
                (50, "2.1.233", 40),
                (40, "bash", 10),
                (10, "tmux: server", 1),
            ],
        )
        assert _count_claude_ancestors(root, start_pid=100) == 1

    def test_older_installed_version_counts(self, tmp_path: Path, monkeypatch) -> None:
        # The pane's Claude still runs 2.1.280 after the symlink auto-updated
        # to 2.1.283 — a nested `claude -p` (2.1.283) must still see 2 ancestors.
        versions = tmp_path / "versions"
        versions.mkdir()
        for v in ("2.1.280", "2.1.283"):
            (versions / v).write_text("")
        link = tmp_path / "claude"
        link.symlink_to(versions / "2.1.283")
        monkeypatch.setattr(hook.shutil, "which", lambda _: str(link))
        assert {"2.1.280", "2.1.283"} <= hook._claude_process_names()

    def test_single_interactive_claude(self, tmp_path: Path) -> None:
        # kikubot-hook -> sh -> claude -> pane-shell -> tmux -> init
        root = _fake_proc(
            tmp_path,
            [
                (100, "kikubot", 99),
                (99, "sh", 50),
                (50, "claude", 40),
                (40, "bash", 10),
                (10, "tmux: server", 1),
            ],
        )
        assert _count_claude_ancestors(root, start_pid=100) == 1

    def test_nested_claude_p(self, tmp_path: Path) -> None:
        # kikubot-hook -> sh -> claude(-p) -> timeout -> bash -> claude(interactive)
        #   -> pane-shell -> tmux -> init
        root = _fake_proc(
            tmp_path,
            [
                (200, "kikubot", 199),
                (199, "sh", 150),
                (150, "claude", 145),
                (145, "timeout", 140),
                (140, "bash", 50),
                (50, "claude", 40),
                (40, "bash", 10),
                (10, "tmux: server", 1),
            ],
        )
        assert _count_claude_ancestors(root, start_pid=200) == 2

    def test_no_claude_in_chain(self, tmp_path: Path) -> None:
        root = _fake_proc(tmp_path, [(5, "kikubot", 4), (4, "bash", 1)])
        assert _count_claude_ancestors(root, start_pid=5) == 0

    def test_comm_with_parens_and_spaces(self, tmp_path: Path) -> None:
        root = tmp_path / "proc"
        (root / "7").mkdir(parents=True)
        (root / "7" / "stat").write_text("7 (weird (a) b) S 6 0 0\n")
        (root / "6").mkdir(parents=True)
        (root / "6" / "stat").write_text("6 (claude) S 1 0 0\n")
        assert _count_claude_ancestors(root, start_pid=7) == 1

    def test_cycle_is_bounded(self, tmp_path: Path) -> None:
        root = _fake_proc(tmp_path, [(3, "claude", 2), (2, "claude", 3)])
        assert _count_claude_ancestors(root, start_pid=3) == 2

    def test_missing_stat_stops_walk(self, tmp_path: Path) -> None:
        # pid 2 has no /proc entry — walk stops cleanly at the gap.
        root = _fake_proc(tmp_path, [(4, "claude", 2)])
        assert _count_claude_ancestors(root, start_pid=4) == 1


class TestHookMainValidation:
    def _run_hook_main(
        self, monkeypatch: pytest.MonkeyPatch, payload: dict, *, tmux_pane: str = ""
    ) -> None:
        monkeypatch.setattr(sys, "argv", ["kikubot", "hook"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        if tmux_pane:
            monkeypatch.setenv("TMUX_PANE", tmux_pane)
        else:
            monkeypatch.delenv("TMUX_PANE", raising=False)
        hook_main()

    def test_missing_session_id(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        monkeypatch.setenv("KIKUBOT_DIR", str(tmp_path))
        self._run_hook_main(
            monkeypatch,
            {"cwd": "/tmp", "hook_event_name": "SessionStart"},
        )
        assert not (tmp_path / "session_map.json").exists()

    def test_invalid_uuid_format(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        monkeypatch.setenv("KIKUBOT_DIR", str(tmp_path))
        self._run_hook_main(
            monkeypatch,
            {
                "session_id": "not-a-uuid",
                "cwd": "/tmp",
                "hook_event_name": "SessionStart",
            },
        )
        assert not (tmp_path / "session_map.json").exists()

    def test_relative_cwd(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        monkeypatch.setenv("KIKUBOT_DIR", str(tmp_path))
        self._run_hook_main(
            monkeypatch,
            {
                "session_id": "550e8400-e29b-41d4-a716-446655440000",
                "cwd": "relative/path",
                "hook_event_name": "SessionStart",
            },
        )
        assert not (tmp_path / "session_map.json").exists()

    def test_non_session_start_event(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        monkeypatch.setenv("KIKUBOT_DIR", str(tmp_path))
        self._run_hook_main(
            monkeypatch,
            {
                "session_id": "550e8400-e29b-41d4-a716-446655440000",
                "cwd": "/tmp",
                "hook_event_name": "Stop",
            },
        )
        assert not (tmp_path / "session_map.json").exists()

    def test_nested_claude_does_not_clobber_map(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        # A nested `claude -p` (2+ claude ancestors) must leave session_map alone.
        monkeypatch.setenv("KIKUBOT_DIR", str(tmp_path))
        monkeypatch.setattr(
            "kikubot.hook._ancestor_chain",
            lambda: ([(9, "kikubot"), (8, "claude"), (5, "claude"), (4, "bash")], True),
        )
        self._run_hook_main(
            monkeypatch,
            {
                "session_id": "550e8400-e29b-41d4-a716-446655440000",
                "cwd": "/home/user/agents/demo",
                "hook_event_name": "SessionStart",
            },
            tmux_pane="%34",
        )
        assert not (tmp_path / "session_map.json").exists()


# The pane's own Claude: kikubot hook -> sh -> claude -> the pane's shell.
_PANE_PID = 4242
_PANE_CLAUDE_CHAIN = [(9, "kikubot"), (8, "sh"), (7, "claude"), (_PANE_PID, "bash")]


class TestPaneTree:
    """Only a Claude inside the pane's own process tree takes the map slot.

    A `claude -p` under a process that left the tree (`(cmd &)`, nohup) has no
    pane Claude above it, so the nested count sees one claude — itself — while
    TMUX_PANE still names the agent's window.
    """

    SID = "550e8400-e29b-41d4-a716-446655440000"

    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        walk: tuple[list[tuple[int, str]], bool] | None,
        tmux_out: str = f"kikubot:@3:{_PANE_PID}:project",
    ) -> dict:
        monkeypatch.setenv("KIKUBOT_DIR", str(tmp_path))
        monkeypatch.setenv("TMUX_PANE", "%7")
        monkeypatch.setenv("KIKUBOT_AGENT_BRIEF", "0")
        monkeypatch.setattr("kikubot.hook._ancestor_chain", lambda: walk)
        monkeypatch.setattr(
            "kikubot.hook.subprocess.run",
            lambda *a, **kw: subprocess.CompletedProcess(
                a[0], 0, stdout=tmux_out + "\n", stderr=""
            ),
        )
        monkeypatch.setattr(sys, "argv", ["kikubot", "hook"])
        payload = {
            "session_id": self.SID,
            "cwd": "/home/user/project",
            "hook_event_name": "SessionStart",
        }
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        hook_main()
        map_file = tmp_path / "session_map.json"
        return json.loads(map_file.read_text()) if map_file.exists() else {}

    def test_the_panes_own_claude_takes_the_slot(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        got = self._run(monkeypatch, tmp_path, (_PANE_CLAUDE_CHAIN, True))
        assert got["kikubot:@3"]["session_id"] == self.SID

    def test_claude_p_adopted_by_init_leaves_the_map(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # `(./run job &)` in a Bash tool call: the job's node outlived its
        # shell, systemd adopted it, the claude -p it runs reaches no pane.
        orphan = [(9, "kikubot"), (8, "sh"), (7, "claude"), (6, "node"), (2, "systemd")]
        assert self._run(monkeypatch, tmp_path, (orphan, True)) == {}

    def test_a_walk_cut_short_still_takes_the_slot(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # An unreadable ancestor (ps timing out) proves nothing: refusing here
        # would silence the real session instead.
        cut = [(9, "kikubot"), (8, "sh"), (7, "claude")]
        got = self._run(monkeypatch, tmp_path, (cut, False))
        assert got["kikubot:@3"]["session_id"] == self.SID

    def test_window_name_may_hold_a_colon(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        got = self._run(
            monkeypatch,
            tmp_path,
            (_PANE_CLAUDE_CHAIN, True),
            tmux_out=f"kikubot:@3:{_PANE_PID}:demo:api",
        )
        assert got["kikubot:@3"]["window_name"] == "demo:api"


class TestAgentBrief:
    """SessionStart must hand the session kikubot's `(send file: …)` protocol.

    Nothing in Claude Code hints at that marker, so without this the agent
    says "I saved it to /tmp/x.pdf" and no attachment is ever sent.
    """

    @staticmethod
    def _run(
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        session_name: str,
        source: str = "startup",
    ) -> str:
        monkeypatch.setenv("KIKUBOT_DIR", str(tmp_path))
        monkeypatch.setenv("TMUX_PANE", "%7")
        monkeypatch.setattr(
            "kikubot.hook._ancestor_chain", lambda: (_PANE_CLAUDE_CHAIN, True)
        )
        monkeypatch.setattr(
            "kikubot.hook.subprocess.run",
            lambda *a, **kw: subprocess.CompletedProcess(
                a[0], 0, stdout=f"{session_name}:@3:{_PANE_PID}:project\n", stderr=""
            ),
        )
        monkeypatch.setattr(sys, "argv", ["kikubot", "hook"])
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps(
                    {
                        "session_id": "550e8400-e29b-41d4-a716-446655440000",
                        "cwd": "/home/user/project",
                        "hook_event_name": "SessionStart",
                        "source": source,
                    }
                )
            ),
        )
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        hook_main()
        return out.getvalue()

    def test_brief_emitted_for_kikubot_window(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        payload = json.loads(self._run(monkeypatch, tmp_path, "kikubot"))
        ctx = payload["hookSpecificOutput"]["additionalContext"]
        assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
        assert "(send file: <absolute path>)" in ctx
        assert "(save link: <url> | <title> | <short note>)" in ctx
        # Claude Code may keep mid-turn text only as a summary (2.1.356).
        assert "in the final reply of your turn" in ctx
        assert "(send photo: <absolute path>)" in ctx
        assert "inline code" in ctx  # what the reader copies, one tap away
        # The map write must still have happened — stdout is the extra, not
        # a replacement for what makes replies arrive at all.
        assert (tmp_path / "session_map.json").exists()

    def test_foreign_tmux_session_gets_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # The operator's own tmux: briefing it would make that Claude emit
        # markers nobody relays.
        assert self._run(monkeypatch, tmp_path, "work") == ""

    def test_custom_session_name_honoured(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("TMUX_SESSION_NAME", "agents")
        assert "send file" in self._run(monkeypatch, tmp_path, "agents")

    def test_opt_out_env(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.setenv("KIKUBOT_AGENT_BRIEF", "0")
        assert self._run(monkeypatch, tmp_path, "kikubot") == ""
        assert (tmp_path / "session_map.json").exists()


class TestTopicRole:
    """A topic's /role rides every SessionStart of the window serving it.

    Kept per topic, not per session, so a restart, /clear or compaction
    never loses it. The binding names the topic; a window still starting has
    none yet, and the topic it was created for (KIKUBOT_TOPIC) answers.
    """

    ROLE = "Only log my gym notes as tasks. Don't ask questions."

    @staticmethod
    def _state(tmp_path: Path, *, bindings: dict, roles: dict) -> None:
        (tmp_path / "state.json").write_text(
            json.dumps({"thread_bindings": bindings, "topic_roles": roles})
        )

    def _ctx(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str = "startup"
    ) -> str:
        out = TestAgentBrief._run(monkeypatch, tmp_path, "kikubot", source)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def test_bound_window_gets_its_topics_role(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("KIKUBOT_TOPIC", raising=False)
        self._state(tmp_path, bindings={"5": {"42": "@3"}}, roles={"5:42": self.ROLE})
        ctx = self._ctx(monkeypatch, tmp_path)
        assert "send file" in ctx  # the brief stays
        assert "/role" in ctx and ctx.endswith(self.ROLE)

    def test_window_still_starting_uses_the_topic_it_was_made_for(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("KIKUBOT_TOPIC", "5:42")
        self._state(tmp_path, bindings={"5": {"7": "@1"}}, roles={"5:42": self.ROLE})
        assert self._ctx(monkeypatch, tmp_path).endswith(self.ROLE)

    def test_the_binding_wins_over_the_env(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # A window adopted by another topic serves that topic now.
        monkeypatch.setenv("KIKUBOT_TOPIC", "5:99")
        self._state(
            tmp_path,
            bindings={"5": {"42": "@3"}},
            roles={"5:42": self.ROLE, "5:99": "someone else's role"},
        )
        ctx = self._ctx(monkeypatch, tmp_path)
        assert ctx.endswith(self.ROLE) and "someone else" not in ctx

    def test_other_topics_role_is_not_shown(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("KIKUBOT_TOPIC", raising=False)
        self._state(tmp_path, bindings={"5": {"42": "@3"}}, roles={"5:8": self.ROLE})
        assert self.ROLE not in self._ctx(monkeypatch, tmp_path)

    def test_role_survives_the_brief_opt_out(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("KIKUBOT_AGENT_BRIEF", "0")
        monkeypatch.delenv("KIKUBOT_TOPIC", raising=False)
        self._state(tmp_path, bindings={"5": {"42": "@3"}}, roles={"5:42": self.ROLE})
        ctx = self._ctx(monkeypatch, tmp_path)
        assert "send file" not in ctx and ctx.endswith(self.ROLE)

    def test_unreadable_state_never_breaks_the_start(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("KIKUBOT_TOPIC", "5:42")
        (tmp_path / "state.json").write_text("{not json")
        ctx = self._ctx(monkeypatch, tmp_path)
        assert "send file" in ctx
        assert (tmp_path / "session_map.json").exists()

    def test_foreign_tmux_gets_no_role(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("KIKUBOT_TOPIC", "5:42")
        self._state(tmp_path, bindings={}, roles={"5:42": self.ROLE})
        assert TestAgentBrief._run(monkeypatch, tmp_path, "work") == ""

    def test_two_bindings_on_one_window_defer_to_the_env(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # A stale binding to a reused window id (tmux restarted) must not
        # hand this window another topic's role.
        monkeypatch.setenv("KIKUBOT_TOPIC", "5:42")
        self._state(
            tmp_path,
            bindings={"5": {"7": "@3", "42": "@3"}},
            roles={"5:42": self.ROLE, "5:7": "stale topic's role"},
        )
        ctx = self._ctx(monkeypatch, tmp_path)
        assert ctx.endswith(self.ROLE) and "stale" not in ctx

    @pytest.mark.parametrize("source", ["resume", "compact"])
    def test_removed_role_is_retracted_where_it_may_linger(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
    ) -> None:
        monkeypatch.delenv("KIKUBOT_TOPIC", raising=False)
        self._state(tmp_path, bindings={"5": {"42": "@3"}}, roles={"5:42": ""})
        assert "were removed" in self._ctx(monkeypatch, tmp_path, source)

    @pytest.mark.parametrize("source", ["startup", "clear"])
    def test_removed_role_is_not_mentioned_to_a_fresh_conversation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
    ) -> None:
        monkeypatch.delenv("KIKUBOT_TOPIC", raising=False)
        self._state(tmp_path, bindings={"5": {"42": "@3"}}, roles={"5:42": ""})
        assert "/role" not in self._ctx(monkeypatch, tmp_path, source)


class TestAskRecord:
    """PreToolUse/PostToolUse on AskUserQuestion keep asks/<session>.json."""

    SID = "11111111-2222-3333-4444-555555555555"
    QUESTIONS = [
        {
            "question": "Which color?",
            "header": "Color",
            "options": [{"label": "Red", "description": "warm"}],
            "multiSelect": False,
        }
    ]

    def _run(self, monkeypatch, tmp_path, payload: dict, capsys=None) -> Path:
        monkeypatch.setenv("KIKUBOT_DIR", str(tmp_path))
        monkeypatch.setattr(sys, "argv", ["kikubot", "hook"])
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
        hook_main()
        return tmp_path / "asks" / f"{self.SID}.json"

    def _payload(self, event: str, tool_use_id: str = "toolu_01Abc", **extra) -> dict:
        return {
            "session_id": self.SID,
            "hook_event_name": event,
            "tool_name": "AskUserQuestion",
            "tool_use_id": tool_use_id,
            "tool_input": {"questions": self.QUESTIONS},
            **extra,
        }

    def test_pre_writes_and_post_removes(self, monkeypatch, tmp_path, capsys) -> None:
        path = self._run(monkeypatch, tmp_path, self._payload("PreToolUse"))
        assert json.loads(path.read_text()) == {
            "id": "toolu_01Abc",
            "questions": self.QUESTIONS,
        }
        assert path.stat().st_mode & 0o777 == 0o600
        # Prints nothing: a PreToolUse hook's stdout is its answer.
        assert capsys.readouterr().out == ""
        self._run(monkeypatch, tmp_path, self._payload("PostToolUse"))
        assert not path.exists()

    def test_post_of_another_call_keeps_the_record(self, monkeypatch, tmp_path) -> None:
        path = self._run(monkeypatch, tmp_path, self._payload("PreToolUse"))
        self._run(monkeypatch, tmp_path, self._payload("PostToolUse", "toolu_old"))
        assert path.exists()

    @pytest.mark.parametrize(
        "change",
        [
            {"tool_name": "Bash"},
            {"tool_use_id": "../../etc"},
            {"tool_input": {"questions": "nope"}},
        ],
    )
    def test_ignores_what_isnt_a_question(self, monkeypatch, tmp_path, change) -> None:
        payload = {**self._payload("PreToolUse"), **change}
        path = self._run(monkeypatch, tmp_path, payload)
        assert not path.exists()
