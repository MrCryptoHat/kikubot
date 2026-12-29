"""Tests for agent_status: the status built from the caches, its JSON (v1) and
its card."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from kikubot import agent_status
from kikubot import session as session_mod
from kikubot.config import config
from kikubot.runtimes import AgentUsage, ModelOption, UsageLimit, get_runtime

NOW = 1_900_000_000.0
_SNAP = {
    "ts": int(NOW) - 5,
    "session_id": "sid-claude",
    "model": {"id": "claude-opus-5-5", "display_name": "Opus 5.5"},
    "effort": "high",
    "thinking": True,
    "cost": {"total_lines_added": 12, "total_lines_removed": 3},
    "context_window": {"used_percentage": 43, "context_window_size": 200000},
    "rate_limits": {
        "five_hour": {"used_percentage": 62, "resets_at": int(NOW) + 8100},
        "seven_day": {"used_percentage": 20, "resets_at": int(NOW) + 3 * 86400},
    },
}


class _FakeSM:
    def __init__(self, runtime="claude", working=False, queued=False):
        self.runtime = runtime
        self.window_states = {"@5": SimpleNamespace(session_id="sid-claude")}
        self.working = working
        self.queued = queued

    def window_runtime(self, binding):
        return self.runtime

    def get_display_name(self, binding):
        return "proj"

    def is_agent_working(self, binding, pane):
        return self.working

    def agent_has_queued_input(self, binding, pane):
        return self.queued

    def can_offer_sibling(self, binding):
        return True

    def can_offer_worktree(self, binding):
        return binding.startswith("@")

    extra_agents: frozenset[str] = frozenset()

    def is_worktree_window(self, binding):
        return binding in self.extra_agents

    def can_delete_agent(self, binding):
        return binding in self.extra_agents

    # The real resolver: siblings (docker:<agent>/<slug>) must resolve to
    # their configured agent exactly as in production.
    split_docker_binding = staticmethod(session_mod.SessionManager.split_docker_binding)
    resolve_docker_target = session_mod.SessionManager.resolve_docker_target


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "agent_status_dir", tmp_path)
    monkeypatch.setattr(config, "usage_limits_enabled", True)
    monkeypatch.setattr(config, "session_map_file", tmp_path / "no-session-map.json")
    from kikubot import hook

    claude_settings = tmp_path / "claude-settings.json"
    monkeypatch.setattr(hook, "_claude_settings_file", lambda: claude_settings)
    for cache in (
        agent_status._panes,
        agent_status._usage,
        agent_status._files,
        agent_status._agents,
        agent_status._models,
    ):
        cache.clear()
    sm = _FakeSM()
    monkeypatch.setattr(session_mod, "session_manager", sm)
    yield SimpleNamespace(dir=tmp_path, sm=sm, claude_settings=claude_settings)
    agent_status._panes.clear()
    agent_status._usage.clear()
    agent_status._models.clear()


def _write(dir_, window, snap):
    (dir_ / f"{window}.json").write_text(json.dumps(snap))


def test_claude_status_from_snapshot(env):
    _write(env.dir, "@5", _SNAP)
    agent_status.note_usage("sid-claude", AgentUsage(context_tokens=86000))
    st = agent_status.build_status("@5", now=NOW)

    assert st.model == "Opus 5.5"
    assert (st.context_pct, st.context_used, st.context_window) == (43, 86000, 200000)
    assert [(lim.id, lim.pct_used, lim.window_minutes) for lim in st.limits] == [
        ("5h", 62.0, 300),
        ("7d", 20.0, 10080),
    ]
    ids = [i.id for i in st.items]
    assert ids[:2] == ["thinking", "lines"]
    assert st.effort == "high"
    assert [c["cmd"] for c in st.commands] == [
        "/sibling",
        "/worktree",
        "/compact",
        "/context",
        "/model",
        "/clear",
        "/rewind",
        "/resume",
        "/bgtask",
        "/diff",
        "/role",
        "/restart",
        "/kill",
    ]
    role = next(c for c in st.commands if c["id"] == "role")
    # Text in: the client asks for it, starting from the inline `role` answer.
    assert role["input"]["prefill"] == "role"
    assert role["input"]["clear"] == "/role off"
    assert role["input"]["max"] > 0 and role["input"]["placeholder"]
    assert role["icon"] in agent_status.ACTION_ICONS


def test_json_v1_shape(env):
    _write(env.dir, "@5", _SNAP)
    agent_status.note_usage("sid-claude", AgentUsage(context_tokens=86000))
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    assert data["v"] == 1 and data["runtime"] == "claude" and data["ts"] == int(NOW)
    assert data["context"] == {"pct": 43, "used": 86000, "window": 200000}
    assert data["limits"][0] == {
        "id": "5h",
        "label": "5 h",
        "pct_used": 62,
        "resets_at": int(NOW) + 8100,
        "window_minutes": 300,
    }
    secs = {s["id"]: s for s in data["sections"]}
    assert [s["id"] for s in data["sections"]] == [
        "model",
        "effort",
        "context",
        "limits",
        "session",
        "commands",
    ]
    assert data["summary"] == ["model", "effort", "context", "limits"]
    assert secs["model"]["selected"] == "opus"
    assert secs["model"]["command"] == "/model {id}"
    assert {"id": "opus", "label": "Opus 5.5"} in secs["model"]["options"]
    assert secs["effort"]["selected"] == "high"
    assert secs["effort"]["command"] == "/effort {id}"
    assert secs["context"] == {
        "type": "meter",
        "id": "context",
        "title": "Context window",
        "pct": 43,
        "caption": "86k of 200k",
    }
    assert secs["limits"]["items"][0] == {
        "label": "5 h",
        "pct": 62,
        "caption": "38% left",
        "resets_at": int(NOW) + 8100,
    }
    assert {"id": "thinking", "label": "Thinking", "value": "on"} in secs["session"][
        "items"
    ]
    compact = next(i for i in secs["commands"]["items"] if i["id"] == "compact")
    assert compact["cmd"] == "/compact" and compact["group"] == "session"
    assert compact["label"] == "Compact context" and compact["confirm"]
    assert "/home" not in json.dumps(data)


def test_mode_choice_section(env):
    rule = "─" * 40
    agent_status.note_pane("@5", f"x\n{rule}\n❯ \n{rule}\n  ⏵⏵ auto mode on\n")
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    mode = next(s for s in data["sections"] if s["id"] == "mode")
    assert mode["type"] == "choice" and mode["selected"] == "auto"
    assert mode["command"] == "/mode {id}"
    assert [o["id"] for o in mode["options"]] == [
        "manual",
        "accept_edits",
        "plan",
        "auto",
    ]


def test_card_shows_used_left_and_reset(env):
    _write(env.dir, "@5", _SNAP)
    card = agent_status.build_status("@5", now=NOW).card(now=NOW)
    assert "👾 proj · Claude Code" in card
    assert "5 h limit: 62% used · 38% left · resets in 2 h 15 min" in card
    assert "Context: 43% · 86k of 200k" in card
    assert "Effort: high" in card


def test_expired_limit_dropped(env):
    snap = dict(_SNAP)
    snap["rate_limits"] = {
        "five_hour": {"used_percentage": 99, "resets_at": int(NOW) - 1}
    }
    _write(env.dir, "@5", snap)
    assert agent_status.build_status("@5", now=NOW).limits == []


def test_account_limits_from_another_window(env):
    # @5 was launched before the tap: no snapshot of its own; limits are the
    # account's, so another window's report stands in.
    _write(env.dir, "@9", _SNAP)
    st = agent_status.build_status("@5", now=NOW)
    assert [lim.id for lim in st.limits] == ["5h", "7d"]
    assert st.model is None


def test_model_running_differs_from_selected(env):
    _write(env.dir, "@5", _SNAP)
    agent_status.note_usage("sid-claude", AgentUsage(model="claude-sonnet-5-5"))
    st = agent_status.build_status("@5", now=NOW)
    assert st.model == "Opus 5.5"
    assert st.model_running == "Sonnet 5.5"
    assert "Answering now: Sonnet 5.5" in st.card(now=NOW)


def test_codex_limits_from_transcript_and_reserved_slash(env):
    env.sm.runtime = "codex"
    agent_status.note_usage(
        "sid-claude",
        AgentUsage(
            context_tokens=19695,
            context_window=258400,
            model="gpt-5.5",
            limits=(UsageLimit("5h", 1.0, int(NOW) + 60, 300),),
        ),
    )
    st = agent_status.build_status("@5", reserved_commands={"status"}, now=NOW)
    assert st.model == "gpt-5.5"
    assert st.context_pct == 8
    assert [lim.id for lim in st.limits] == ["5h"]
    # Codex's context command is /status — the bot's own command, never the agent's.
    cmds = [c["cmd"] for c in st.commands]
    assert "/status" not in cmds
    assert "/rewind" not in cmds  # Claude Code's, not Codex's


@pytest.mark.parametrize(
    ("pane", "working", "expected"),
    [
        (None, False, "gone"),
        ("❯ \n", True, "working"),
        ("❯ \n", False, "idle"),
    ],
)
def test_state_from_pane(env, pane, working, expected):
    env.sm.working = working
    agent_status.note_pane("@5", pane)
    assert agent_status.build_status("@5", now=NOW).state == expected


def test_stale_pane_says_nothing(env, monkeypatch):
    agent_status.note_pane("@5", "❯ \n")
    real = time.monotonic
    monkeypatch.setattr(
        agent_status.time, "monotonic", lambda: real() + agent_status.PANE_FRESH_SEC + 1
    )
    assert agent_status.build_status("@5", now=NOW).state is None


def test_sessions_state_keeps_the_last_capture_of_any_age(env, monkeypatch):
    # A stalled poll must not read as every agent gone (inline `sessions`).
    env.sm.working = True
    agent_status.note_pane("@5", "❯ \n")
    real = time.monotonic
    monkeypatch.setattr(
        agent_status.time,
        "monotonic",
        lambda: real() + agent_status.PANE_FRESH_SEC * 10,
    )
    assert agent_status.agent_state("@5") == "working"


def test_sessions_state_before_the_first_capture_is_unknown(env):
    assert agent_status.agent_state("@5") == "unknown"
    agent_status.note_pane("@5", None)
    assert agent_status.agent_state("@5") == "gone"


def test_a_failing_provider_does_not_sink_the_card(env, monkeypatch):
    def boom(src):
        raise RuntimeError("x")

    monkeypatch.setattr(agent_status, "ITEM_PROVIDERS", [boom])
    st = agent_status.build_status("@5", now=NOW)
    assert st.items == [] and st.name == "proj"


def test_write_agent_settings(tmp_path, monkeypatch):
    from kikubot import hook

    user = tmp_path / "settings.json"
    user.write_text(
        json.dumps({"statusLine": {"type": "command", "command": "x", "padding": 2}})
    )
    monkeypatch.setattr(hook, "_claude_settings_file", lambda: user)
    monkeypatch.setattr(hook, "_find_kikubot_path", lambda: "/venv/bin/kikubot")
    monkeypatch.setattr(config, "config_dir", tmp_path)
    monkeypatch.setattr(config, "agent_status_dir", tmp_path / "agent_status")

    path = agent_status.write_agent_settings(statusline=True)
    assert path is not None
    settings = json.loads(path.read_text())
    sl = settings["statusLine"]
    assert sl["padding"] == 2
    assert sl["command"].startswith("/venv/bin/kikubot statusline ")
    assert sl["command"].endswith(f" {config.tmux_session_name}")
    for event in ("PreToolUse", "PostToolUse"):
        ask, turn = settings["hooks"][event]
        assert ask["matcher"] == "AskUserQuestion"
        assert ask["hooks"][0]["command"] == "/venv/bin/kikubot hook"
        assert turn["hooks"][0]["command"] == "/venv/bin/kikubot hook --turn"
        assert turn["hooks"][0]["async"] is True
    assert {"UserPromptSubmit", "Stop", "Interrupt"} <= set(settings["hooks"])


def test_agent_settings_without_statusline(tmp_path, monkeypatch):
    from kikubot import hook

    monkeypatch.setattr(hook, "_find_kikubot_path", lambda: "/venv/bin/kikubot")
    monkeypatch.setattr(config, "config_dir", tmp_path)
    path = agent_status.write_agent_settings(statusline=False)
    assert path is not None
    settings = json.loads(path.read_text())
    from kikubot.hook import TURN_EVENTS

    assert "statusLine" not in settings and set(settings["hooks"]) == set(TURN_EVENTS)


def test_per_model_weekly_limit(env):
    snap = dict(_SNAP)
    snap["rate_limits"] = {
        "seven_day_fable": {"used_percentage": 4, "resets_at": int(NOW) + 3600}
    }
    _write(env.dir, "@5", snap)
    st = agent_status.build_status("@5", now=NOW)
    assert [(lim.id, lim.window_minutes) for lim in st.limits] == [("7d_fable", 10080)]
    assert json.loads(st.to_json())["limits"][0]["label"] == "7 days · Fable"


def test_mode_and_shells_from_footer(env):
    rule = "─" * 40
    agent_status.note_pane(
        "@5", f"x\n{rule}\n❯ \n{rule}\n  ⏸ plan mode on · 2 shells · ← 1 agent\n"
    )
    st = agent_status.build_status("@5", now=NOW)
    assert st.mode == "plan"
    assert {i.id: i.value for i in st.items}["shells"] == "2"
    assert "Mode: Plan" in st.card(now=NOW)


def test_branch_from_git_head(env, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/feature/x\n")
    env.sm.window_states["@5"] = SimpleNamespace(session_id="sid-claude", cwd=str(repo))
    items = {i.id: i.value for i in agent_status.build_status("@5", now=NOW).items}
    assert items["branch"] == "feature/x"


def test_branch_of_a_worktree(tmp_path):
    main_git = tmp_path / "main" / ".git" / "worktrees" / "wt"
    main_git.mkdir(parents=True)
    (main_git / "HEAD").write_text("ref: refs/heads/wt-branch\n")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {main_git}\n")
    assert agent_status.git_branch(str(wt)) == "wt-branch"


@pytest.mark.parametrize(
    "runtime,binding,codex,voice",
    [
        ("claude", "@5", "/bin/codex", True),  # through a relay
        ("claude", "@5", None, False),  # no Codex to relay through
        ("codex", "@5", "/bin/codex", True),  # its own session
        ("codex", "docker:box", "/bin/codex", False),  # not the host's daemon
        ("grok", "@5", "/bin/codex", False),
    ],
)
def test_voice_flag_says_whether_a_call_goes_through(
    env, monkeypatch, runtime, binding, codex, voice
):
    monkeypatch.setattr(get_runtime("codex"), "cli_binary", lambda: codex)
    rt = get_runtime(runtime)
    assert (agent_status.voice_route(rt, binding) != "") is voice
    env.sm.runtime = runtime
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    if binding == "@5":
        assert data["voice"] is voice  # false is sent too, never left out


def test_model_without_aliases_opens_the_cli_picker(env):
    env.sm.runtime = "codex"
    agent_status.note_usage("sid-claude", AgentUsage(model="gpt-5.5"))
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    model = next(s for s in data["sections"] if s["id"] == "model")
    assert model["command"] == "/model"
    assert model["options"] == [{"id": "current", "label": "gpt-5.5"}]


def test_snapshot_of_another_session_is_ignored(env):
    # Window ids restart with tmux: @5.json may be a previous window's.
    _write(env.dir, "@5", {**_SNAP, "session_id": "someone-else"})
    st = agent_status.build_status("@5", now=NOW)
    assert st.model is None and st.effort is None
    assert [lim.id for lim in st.limits] == ["5h", "7d"]  # account-wide still


def test_resumed_session_matches_the_hook_id(env):
    (env.dir / "map.json").write_text(
        json.dumps({f"{config.tmux_session_name}:@5": {"session_id": "new-sid"}})
    )
    config.session_map_file = env.dir / "map.json"
    _write(env.dir, "@5", {**_SNAP, "session_id": "new-sid"})
    assert agent_status.build_status("@5", now=NOW).model == "Opus 5.5"


def test_flag_off_serves_no_snapshot(env, monkeypatch):
    monkeypatch.setattr(config, "usage_limits_enabled", False)
    _write(env.dir, "@5", _SNAP)
    st = agent_status.build_status("@5", now=NOW)
    assert st.model is None and st.limits == []


def test_freshest_limit_wins_across_windows(env):
    _write(env.dir, "@5", _SNAP)  # 5h at 62%
    newer = {
        **_SNAP,
        "session_id": "other",
        "rate_limits": {
            "five_hour": {"used_percentage": 70, "resets_at": int(NOW) + 8100}
        },
    }
    _write(env.dir, "@9", newer)
    lims = {
        lim.id: lim.pct_used for lim in agent_status.build_status("@5", now=NOW).limits
    }
    assert lims["5h"] == 70.0


def test_docker_binding_gets_no_host_limits(env):
    _write(env.dir, "@9", _SNAP)
    env.sm.window_states["docker:a"] = SimpleNamespace(session_id="x")
    assert agent_status.build_status("docker:a", now=NOW).limits == []


def _docker_agent(name, host_account):
    from kikubot.config import DockerAgentConfig

    return DockerAgentConfig(
        name=name,
        container=name,
        workspace_host_path=Path("/w"),
        claude_home_host_path=Path("/c"),
        ipc_dir=Path("/i"),
        session_map_path=Path("/s"),
        host_account=host_account,
    )


@pytest.mark.parametrize(
    ("binding", "has_limits"),
    [
        ("docker:shared", True),
        ("docker:shared/two", True),  # a sibling shares its container's login
        ("docker:own", False),
        ("docker:own/two", False),
    ],
)
def test_docker_limits_follow_the_host_account_flag(
    env, monkeypatch, binding, has_limits
):
    monkeypatch.setattr(
        config,
        "docker_agents",
        [_docker_agent("shared", True), _docker_agent("own", False)],
    )
    _write(env.dir, "@9", _SNAP)
    env.sm.window_states[binding] = SimpleNamespace(session_id="x")
    st = agent_status.build_status(binding, now=NOW)
    assert bool(st.limits) is has_limits
    if has_limits:
        assert [lim.id for lim in st.limits] == ["5h", "7d"]
    # The flag is about the account, not the settings: no host effort.
    assert st.effort is None


def test_no_mode_picker_while_a_dialog_waits(env, monkeypatch):
    rule = "─" * 40
    agent_status.note_pane("@5", f"x\n{rule}\n❯ \n{rule}\n  ⏵⏵ auto mode on\n")
    monkeypatch.setattr("kikubot.terminal_parser.is_interactive_ui", lambda p: True)
    assert agent_status.build_status("@5", now=NOW).mode is None


def test_one_m_tag_is_not_a_model_switch(env):
    snap = {**_SNAP, "model": {"id": "claude-opus-5-5[1m]", "display_name": "Opus 5.5"}}
    _write(env.dir, "@5", snap)
    agent_status.note_usage("sid-claude", AgentUsage(model="claude-opus-5-5"))
    assert agent_status.build_status("@5", now=NOW).model_running is None


def test_json_never_exceeds_the_inline_cap(env, monkeypatch):
    big = [agent_status.Item(f"r{i}", "x" * 50, "y" * 50) for i in range(80)]
    monkeypatch.setattr(agent_status, "ITEM_PROVIDERS", [lambda src: big])
    _write(env.dir, "@5", _SNAP)
    text = agent_status.build_status("@5", now=NOW).to_json()
    assert len(text) <= agent_status.MAX_JSON_CHARS
    assert json.loads(text)["v"] == 1


def test_over_the_cap_the_session_menu_is_kept(env, monkeypatch):
    """The menu was the last section, so it went first: a busy agent's client
    lost every action. Long lists go first now."""
    big = [agent_status.Item(f"r{i}", "x" * 50, "y" * 50) for i in range(80)]
    monkeypatch.setattr(agent_status, "ITEM_PROVIDERS", [lambda src: big])
    _write(env.dir, "@5", _SNAP)
    st = agent_status.build_status("@5", now=NOW)
    st.files = [f"src/module_{i}.py" for i in range(150)]
    out = json.loads(st.to_json())
    ids = [s["id"] for s in out["sections"]]
    assert "commands" in ids
    assert "files" not in ids and "session" not in ids


def test_old_window_without_snapshot_reads_well(env):
    agent_status.note_usage(
        "sid-claude", AgentUsage(context_tokens=720000, model="claude-opus-5-5")
    )
    st = agent_status.build_status("@5", now=NOW)
    assert st.model == "Opus 5.5"
    assert (st.context_pct, st.context_window) == (72, 1_000_000)
    # Below 200k the window could be either size: no guess.
    agent_status._usage.clear()
    agent_status.note_usage("sid-claude", AgentUsage(context_tokens=150000))
    st = agent_status.build_status("@5", now=NOW)
    assert st.context_pct is None and st.context_window is None


def test_effort_from_claude_settings_for_an_old_window(env):
    env.claude_settings.write_text(
        json.dumps(
            {
                "effortLevel": "high",
                "modelSettings": {"claude-opus-5-5": {"effortLevel": "xhigh"}},
            }
        )
    )
    agent_status.note_usage("sid-claude", AgentUsage(model="claude-opus-5-5"))
    st = agent_status.build_status("@5", now=NOW)
    assert st.effort == "xhigh"
    data = json.loads(st.to_json())
    assert data["summary"][:2] == ["model", "effort"]


def test_every_alias_named_with_its_version(env):
    # Another window ran Fable 5.2: the picker names the alias with it.
    _write(
        env.dir,
        "@9",
        {
            **_SNAP,
            "session_id": "x",
            "model": {"id": "claude-fable-5-2", "display_name": "Fable 5.2"},
        },
    )
    agent_status.note_usage("sid-claude", AgentUsage(model="claude-opus-5-5"))
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    model = next(s for s in data["sections"] if s["id"] == "model")
    labels = {o["id"]: o["label"] for o in model["options"]}
    assert labels["opus"] == "Opus 5.5" and model["selected"] == "opus"
    assert labels["fable"] == "Fable 5.2"
    assert labels["haiku"] == "Haiku"  # never seen here: no version to claim


def test_a_newer_version_of_the_selected_model_is_offered(env):
    # The window stayed on 5.5; another one already runs 5.6.
    _write(env.dir, "@5", _SNAP)
    _write(
        env.dir,
        "@7",
        {
            **_SNAP,
            "session_id": "s-7",
            "model": {"id": "claude-opus-5-6[1m]", "display_name": "Opus 5.6"},
        },
    )
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    model = next(s for s in data["sections"] if s["id"] == "model")
    assert model["selected"] == "claude-opus-5-5"
    assert model["options"][:2] == [
        {"id": "opus", "label": "Opus 5.6"},
        {"id": "claude-opus-5-5", "label": "Opus 5.5"},
    ]


_MENU = (
    ModelOption("opus", "Opus 5.6", "claude-opus-5-6"),
    ModelOption("fable", "Fable 5.2", "claude-fable-5-2"),
    ModelOption("claude-opus-5-5", "Opus 5.5", "claude-opus-5-5", older=True),
    ModelOption("claude-fable-5-1", "Fable 5.1", "claude-fable-5-1", older=True),
)


def _picker(model_id: str, name: str, dir_) -> tuple[dict, list[str]]:
    """The model section for a session on ``model_id``, and «More models»."""
    snap = {**_SNAP, "model": {"id": model_id, "display_name": name}}
    _write(dir_, "@5", snap)
    st = agent_status.build_status("@5", now=NOW)
    section = next(
        s for s in json.loads(st.to_json())["sections"] if s["id"] == "model"
    )
    more = json.loads(st.more_models_json() or '{"options": []}')
    return section, [o["label"] for o in more["options"]]


def test_the_picker_offers_the_clis_own_menu(env):
    agent_status.note_models("claude", _MENU)
    section, more = _picker("claude-opus-5-6[1m]", "Opus 5.6", env.dir)
    assert section["selected"] == "opus" and section["command"] == "/model {id}"
    assert [o["label"] for o in section["options"]] == ["Opus 5.6", "Fable 5.2"]
    assert section["more"]["result"] == agent_status.MORE_MODELS_RESULT
    assert more == ["Opus 5.5", "Fable 5.1"]


def test_an_older_selected_model_is_shown_with_the_main_ones(env):
    agent_status.note_models("claude", _MENU)
    section, more = _picker("claude-opus-5-5", "Opus 5.5", env.dir)
    assert section["selected"] == "claude-opus-5-5"
    labels = [o["label"] for o in section["options"]]
    assert labels == ["Opus 5.6", "Opus 5.5", "Fable 5.2"]
    assert more == ["Fable 5.1"]


def test_a_model_gone_from_the_menu_stays_selected(env):
    agent_status.note_models("claude", _MENU)
    section, _ = _picker("claude-opus-4-1", "Opus 4.1", env.dir)
    assert section["selected"] == "claude-opus-4-1"
    assert {"id": "claude-opus-4-1", "label": "Opus 4.1"} in section["options"]


def test_a_failed_ask_keeps_the_menu(env):
    agent_status.note_models("claude", _MENU)
    agent_status.note_models("claude", ())
    assert agent_status._models["claude"] == _MENU


def test_a_container_with_its_own_login_keeps_the_aliases(env, monkeypatch):
    agent_status.note_models("claude", _MENU)
    monkeypatch.setattr(agent_status, "spends_host_account", lambda binding: False)
    section, more = _picker("claude-opus-5-6", "Opus 5.6", env.dir)
    assert [o["id"] for o in section["options"]] == ["opus", "fable", "sonnet", "haiku"]
    assert "more" not in section and more == []


def test_newest_version_is_compared_by_number():
    ids = ["claude-opus-5-9", "claude-opus-5-10[1m]", "claude-opus-5-20270101"]
    newest = agent_status._newest_by_alias((("opus", "Opus"),), ids)
    assert newest == {"opus": "claude-opus-5-10[1m]"}


def test_branch_at_top_level(env, tmp_path):
    repo = tmp_path / "r"
    (repo / ".git").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    env.sm.window_states["@5"] = SimpleNamespace(session_id="sid-claude", cwd=str(repo))
    assert (
        json.loads(agent_status.build_status("@5", now=NOW).to_json())["branch"]
        == "main"
    )


def test_old_window_learns_its_window_from_a_snapshot(env):
    _write(
        env.dir,
        "@9",
        {
            **_SNAP,
            "session_id": "x",
            "model": {"id": "claude-opus-5-5", "display_name": "Opus 5.5"},
            "context_window": {"context_window_size": 200000},
        },
    )
    agent_status.note_usage(
        "sid-claude", AgentUsage(context_tokens=150000, model="claude-opus-5-5")
    )
    st = agent_status.build_status("@5", now=NOW)
    assert (st.context_pct, st.context_window) == (75, 200000)


def test_docker_binding_gets_no_host_effort(env):
    env.claude_settings.write_text(json.dumps({"effortLevel": "max"}))
    env.sm.window_states["docker:a"] = SimpleNamespace(session_id="x")
    assert agent_status.build_status("docker:a", now=NOW).effort is None


def _assistant(*blocks):
    return {"type": "assistant", "message": {"content": list(blocks)}}


def _user(content):
    return {"type": "user", "message": {"content": content}}


def test_files_and_subagents_from_the_transcript(env, tmp_path):
    from kikubot.runtimes import CLAUDE

    env.sm.window_states["@5"] = SimpleNamespace(session_id="sid-claude", cwd="/p/proj")
    batch1 = [
        _assistant(
            {
                "type": "tool_use",
                "id": "e1",
                "name": "Edit",
                "input": {"file_path": "/p/proj/src/a.py"},
            },
            {
                "type": "tool_use",
                "id": "e2",
                "name": "Write",
                "input": {"file_path": "/elsewhere/notes.md"},
            },
            {
                "type": "tool_use",
                "id": "ag1",
                "name": "Agent",
                "input": {"description": "Review the diff"},
            },
            {
                "type": "tool_use",
                "id": "ag2",
                "name": "Agent",
                "input": {"description": "Quick lookup"},
            },
        ),
        _user(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "ag1",
                    "content": "Async agent launched successfully.",
                }
            ]
        ),
        _user(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "ag2",
                    "content": [{"type": "text", "text": "Found it."}],
                }
            ]
        ),
    ]
    agent_status.note_usage("sid-claude", CLAUDE.latest_usage(batch1))
    st = agent_status.build_status("@5", now=NOW)
    assert st.files == ["src/a.py", "notes.md"]  # never an absolute path
    assert st.agents == [("ag1", "Review the diff")]  # ag2 finished in the foreground
    data = json.loads(st.to_json())
    secs = {s["id"]: s for s in data["sections"]}
    assert secs["files"]["title"] == "Files changed (2)"
    assert secs["agents"]["items"][0]["label"] == "Review the diff"

    done = _user(
        "<task-notification>\n<task-id>x</task-id>\n<tool-use-id>ag1</tool-use-id>\n<status>completed</status>"
    )
    agent_status.note_usage("sid-claude", CLAUDE.latest_usage([done]))
    assert agent_status.build_status("@5", now=NOW).agents == []


def test_remote_control_from_the_pane():
    from kikubot.runtimes import CLAUDE

    rule = "─" * 40
    connected = (
        f"x\n{'─' * 30} /rc active ─\n❯ \n{rule}\n  ⏵⏵ auto mode on · ← 1 agent /rc\n"
    )
    available = f"x\n{rule}\n❯ \n{rule}\n  ⏵⏵ auto mode on · ← 1 agent /rc\n"
    off = f"x\n{rule}\n❯ \n{rule}\n  ⏵⏵ auto mode on\n"
    assert CLAUDE.remote_control(connected) == "connected"
    assert CLAUDE.remote_control(available) == "available"
    assert CLAUDE.remote_control(off) is None


def test_version_and_output_style_rows(env):
    _write(env.dir, "@5", {**_SNAP, "version": "2.1.322", "output_style": "default"})
    items = {i.id: i.value for i in agent_status.build_status("@5", now=NOW).items}
    assert items["version"] == "2.1.322" and items["output_style"] == "default"


def test_a_report_mentioning_launched_still_ends_the_subagent(env):
    from kikubot.runtimes import CLAUDE

    batch = [
        _assistant(
            {
                "type": "tool_use",
                "id": "ag3",
                "name": "Agent",
                "input": {"description": "Start it"},
            }
        ),
        _user(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "ag3",
                    "content": "I launched the server on :8080.",
                }
            ]
        ),
    ]
    agent_status.note_usage("sid-claude", CLAUDE.latest_usage(batch))
    assert agent_status.build_status("@5", now=NOW).agents == []


def test_a_foreground_subagent_ending_in_a_later_batch(env):
    # Its result arrives minutes later, in another monitor batch.
    from kikubot.runtimes import CLAUDE

    start = [
        _assistant(
            {
                "type": "tool_use",
                "id": "ag4",
                "name": "Agent",
                "input": {"description": "Long job"},
            }
        )
    ]
    agent_status.note_usage("sid-claude", CLAUDE.latest_usage(start))
    assert agent_status.build_status("@5", now=NOW).agents == [("ag4", "Long job")]
    later = [_user([{"type": "tool_result", "tool_use_id": "ag4", "content": "Done."}])]
    agent_status.note_usage("sid-claude", CLAUDE.latest_usage(later))
    assert agent_status.build_status("@5", now=NOW).agents == []


def test_session_actions_shape(env):
    """Every action is a command the topic accepts, grouped, and the ones a
    client must confirm or show in the terminal say so."""
    st = agent_status.build_status("@5", now=NOW)
    by_id = {c["id"]: c for c in st.commands}
    assert {c["group"] for c in st.commands} <= {"new", "session", "danger"}
    assert by_id["sibling"]["group"] == by_id["worktree"]["group"] == "new"
    assert by_id["restart"]["group"] == by_id["end"]["group"] == "danger"
    for danger in ("restart", "end", "clear", "compact"):
        assert by_id[danger]["confirm"]
    assert by_id["rewind"]["terminal"] and by_id["resume"]["terminal"]
    assert "confirm" not in by_id["rewind"] and "terminal" not in by_id["restart"]
    assert by_id["background"]["cmd"] == "/bgtask"  # never the CLI's /bg
    assert all(c["icon"] in agent_status.ACTION_ICONS for c in st.commands)


def test_delete_is_offered_only_for_an_extra_agent(env):
    """As on the panel: a main topic holds the project's history, no delete."""
    st = agent_status.build_status("@5", now=NOW)
    assert "delete" not in {c["id"] for c in st.commands}
    env.sm.extra_agents = frozenset({"@5"})
    st = agent_status.build_status("@5", now=NOW)
    delete = {c["id"]: c for c in st.commands}["delete"]
    assert delete["cmd"] == "/delete" and delete["group"] == "danger"
    assert "confirm" not in delete  # the bot asks, with what would be lost


def test_docker_topic_offers_no_worktree(env):
    st = agent_status.build_status("docker:assistant", now=NOW)
    assert "worktree" not in {c["id"] for c in st.commands}


_ASK_SID = "11111111-2222-3333-4444-555555555555"
_ASK_FIXTURES = Path(__file__).parent.parent / "fixtures" / "ask"


def _ask_record(description: str = "warm") -> dict:
    return {
        "id": "toolu_01ExampleQuestionId0000",
        "questions": [
            {
                "question": "Which color?",
                "header": "Color",
                "options": [
                    {"label": label, "description": description}
                    for label in ("Red", "Green", "Blue")
                ],
            },
            {
                "question": "Which pets?",
                "header": "Pets",
                "options": [{"label": "Cat"}, {"label": "Dog"}, {"label": "Fish"}],
                "multiSelect": True,
            },
        ],
    }


@pytest.fixture
def asking(env, monkeypatch):
    env.sm.window_states["@5"] = SimpleNamespace(session_id=_ASK_SID)
    monkeypatch.setattr(config, "config_dir", env.dir)
    (env.dir / "asks").mkdir()

    def put(record: dict, pane: str) -> None:
        (env.dir / "asks" / f"{_ASK_SID}.json").write_text(json.dumps(record))
        agent_status.note_pane("@5", (_ASK_FIXTURES / f"{pane}.txt").read_text())

    return put


def test_status_says_a_question_waits_but_not_what(asking):
    asking(_ask_record(), "q1")
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    assert data["state"] == "waiting"
    # No message text in the status: the question comes from inline `ask`.
    assert data["ask"] == {
        "id": "toolu_01ExampleQuestionId0000",
        "kind": "widget",
        "step": 1,
        "count": 2,
    }
    assert agent_status.pending_ask("@5") is not None


def test_no_question_once_it_left_the_screen(asking):
    asking(_ask_record(), "after_esc")
    assert "ask" not in json.loads(agent_status.build_status("@5", now=NOW).to_json())
    assert agent_status.pending_ask("@5") is None


@pytest.mark.parametrize(
    "tokens,pct,window,compacts_at",
    [
        (112000, 28, 1_000_000, 400_000),  # «auto» compacts a 1M model at 400k
        (446000, 45, 1_000_000, 1_000_000),  # an older session: the whole window
        (188000, 47, 1_000_000, 400_000),
        (12000, 3, 1_000_000, 400_000),  # a few percent still lands on a point
        (86000, 43, 200_000, 200_000),
        (50000, 20, None, 250_000),  # no window known: the estimate, rounded
        (1000, 0, 1_000_000, 1_000_000),
    ],
)
def test_the_percentage_counts_against_where_it_compacts(
    tokens, pct, window, compacts_at
):
    assert agent_status.compact_window(tokens, pct, window) == compacts_at


def test_context_shows_real_tokens_of_the_compact_point(env):
    snap = dict(_SNAP)
    snap["context_window"] = {
        "used_percentage": 28,
        "context_window_size": 1_000_000,
        "total_input_tokens": 112000,
    }
    _write(env.dir, "@5", snap)
    st = agent_status.build_status("@5", now=NOW)
    # Was 280k of 1.0M: the percentage times the model's window.
    assert (st.context_used, st.context_window, st.context_max) == (
        112000,
        400_000,
        1_000_000,
    )
    data = json.loads(st.to_json())
    assert data["context"] == {
        "pct": 28,
        "used": 112000,
        "window": 400000,
        "max": 1000000,
    }
    meter = next(s for s in data["sections"] if s["id"] == "context")
    assert meter["caption"] == "112k of 400k, then it compacts"
    assert "112k of 400k, then it compacts" in st.card()


# --- activity, last_error and the «Now» rows (status.v1) --------------------


def _box(*above: str, footer: str = "  ⏵⏵ auto mode on") -> str:
    return "\n".join([*above, "─" * 40, "  ❯ ", "─" * 40, footer]) + "\n"


def test_a_retrying_agent(env):
    from kikubot import turn_state

    env.sm.working = True
    turn_state.tracker().apply(
        {"ts": NOW - 30, "w": "@5", "ev": "UserPromptSubmit", "pid": "p"}
    )
    agent_status.note_pane(
        "@5", _box("✻ 529 Overloaded · retrying in 15s · attempt 6/10")
    )
    st = agent_status.build_status("@5", now=NOW)
    data = json.loads(st.to_json())
    assert data["state"] == "working" and data["activity"] == "retrying"
    (now,) = [s for s in data["sections"] if s["id"] == "now"]
    assert now["items"] == [
        {
            "id": "retry",
            "label": "Server overloaded, retrying",
            "value": "attempt 6 of 10, next in 15 s",
        }
    ]


def test_a_running_tool_and_background_commands(env):
    from kikubot import turn_state

    env.sm.working = True
    tr = turn_state.tracker()
    tr.apply({"ts": NOW - 300, "w": "@5", "ev": "UserPromptSubmit", "pid": "p"})
    tr.apply(
        {
            "ts": NOW - 240,
            "w": "@5",
            "ev": "PreToolUse",
            "pid": "p",
            "tool": "Bash",
            "tuid": "t",
        }
    )
    agent_status.note_pane(
        "@5",
        _box(
            "✻ Onioning… (5m 0s · ↓ 104 tokens)",
            footer="  ⏵⏵ auto mode on · 1 shell · ↓ to manage",
        ),
    )
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    assert data["activity"] == "tool"
    (now,) = [s for s in data["sections"] if s["id"] == "now"]
    assert {i["id"]: i["value"] for i in now["items"]} == {
        "tool": "Bash · 4 min",
        "background": "1",
    }


@pytest.mark.parametrize(
    ("hook_error", "text", "kind"),
    [
        ("authentication_failed", None, "login"),
        ("unknown", "Please run /login · API Error: 401", "login"),
        ("rate_limit", None, "limit"),
        (None, "API Error: Opus 5.5's safeguards flagged this session", "safeguards"),
        (
            None,
            "Claude Code can't use your Claude subscription, usually because a payment is past due",
            "billing",
        ),
        ("server_error", None, "temporary"),
        ("unknown", "API Error: 400 bad request", "temporary"),
        (None, None, None),
    ],
)
def test_error_kind(hook_error, text, kind):
    assert agent_status._error_kind(hook_error, text) == kind


def test_an_idle_agent_whose_turn_failed(env):
    env.sm.working = False
    agent_status.note_pane("@5", _box("∷ API Error: 401 · Please run /login"))
    agent_status.note_usage(
        "sid-claude", AgentUsage(api_error="Please run /login · API Error: 401")
    )
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    assert data["state"] == "idle" and data["last_error"] == {"kind": "login"}
    assert "activity" not in data
    agent_status.note_usage("sid-claude", AgentUsage(api_error=""))  # a reply came
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    assert "last_error" not in data


def test_the_status_says_typing_follows_the_turn(env):
    data = json.loads(agent_status.build_status("@5", now=NOW).to_json())
    assert data["typing"] == "turn"
