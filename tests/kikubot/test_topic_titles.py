"""Tests for extra-agent topic titles: both shapes read, the old ones renamed.

What has to hold: a title of either shape names the same agent, new titles
start with the project's own title, and the rename plan touches only titles
the bot made in the old shape, never one the owner renamed.
"""

from __future__ import annotations

import os

import pytest

from kikubot import topic_titles as tt

U, CHAT = 1, -100


@pytest.mark.parametrize(
    ("title", "agent", "project"),
    [
        ("➕ app-notes", "app-notes", "app-notes"),
        ("🌳 app · fix login", "app · fix login", "app · fix login"),
        ("App ✚ notes", "App-notes", "App"),
        ("App ✚️ notes", "App-notes", "App"),
        ("App ➕ notes", "App-notes", "App"),
        ("My App 🌳 fix login", "My App · fix login", "My App"),
        ("  my-app  ", "my-app", "my-app"),
        ("➕", "", ""),
    ],
)
def test_both_shapes_name_the_same_agent(title, agent, project) -> None:
    assert tt.agent_name(title) == agent
    assert tt.project(title) == project


def test_new_topics_get_the_old_shape_when_switched_off(monkeypatch) -> None:
    monkeypatch.setattr(tt, "INLINE", False)
    assert tt.sibling("App", "notes", "app-2-notes") == "➕ app-2-notes"
    assert tt.worktree("App", "fix", "app · fix") == "🌳 app · fix"
    monkeypatch.setattr(tt, "INLINE", True)
    assert tt.sibling("App", "notes", "app-2-notes") == "App ✚ notes"
    assert tt.worktree("App", "fix", "app · fix") == "App 🌳 fix"
    assert len(tt.sibling("A" * 200, "x", "a-x")) == tt.MAX_TITLE


def _state(**extra) -> dict:
    state = {
        "thread_bindings": {},
        "thread_directory_memory": {},
        "window_display_names": {},
        "window_states": {},
        "group_chat_ids": {},
        "sub_agent_topics": [],
        "topic_agent_names": {},
        "worktree_meta": {},
    }
    state.update(extra)
    for per in ("thread_bindings", "thread_directory_memory", "worktree_meta"):
        for t in state[per].get(str(U), {}):
            state["group_chat_ids"].setdefault(f"{U}:{t}", CHAT)
    return state


def _plan(state: dict) -> dict[int, tuple[str, str]]:
    return {r.thread_id: (r.old, r.new) for r in tt.plan_retitles(state)}


def test_container_siblings_split_on_their_agent_name() -> None:
    state = _state(
        thread_bindings={
            str(U): {
                "10": "docker:helper",
                "11": "docker:helper/notes",
                "12": "docker:helper/shop-list",
                "13": "docker:helper/x",
            }
        },
        window_display_names={
            "docker:helper/notes": "helper-notes",
            "docker:helper/shop-list": "➕ helper-shop-list",
            "docker:helper/x": "Groceries",  # the owner's own name
        },
        topic_titles={f"{U}:10": "Helper"},
    )
    assert _plan(state) == {
        11: ("➕ helper-notes", "Helper ✚ notes"),
        12: ("➕ helper-shop-list", "Helper ✚ shop-list"),
    }


def test_a_tmux_sibling_splits_on_the_longest_parent_name(tmp_path) -> None:
    # «my-app-2-notes» can't be split on a hyphen: the parent's name decides.
    folder, link = tmp_path / "my-app", tmp_path / "link"
    folder.mkdir()
    os.symlink(folder, link)
    state = _state(
        thread_bindings={str(U): {"20": "@3"}},
        thread_directory_memory={str(U): {"20": str(folder), "21": str(link)}},
        window_display_names={"@3": "my-app-2"},
        sub_agent_topics=[f"{U}:21"],
        topic_agent_names={f"{U}:21": "my-app-2-notes"},
    )
    assert _plan(state) == {21: ("➕ my-app-2-notes", "my-app-2 ✚ notes")}
    state["topic_titles"] = {f"{U}:20": "My App"}
    assert _plan(state)[21][1] == "My App ✚ notes"


def test_worktrees_keep_their_task_and_skip_renamed_or_orphaned(tmp_path) -> None:
    def meta(task: str, status: str = "active") -> dict:
        return {
            "repo": str(tmp_path),
            "repo_name": "app",
            "branch": "wt/x",
            "base_branch": "main",
            "path": "/w/x",
            "task_title": task,
            "status": status,
        }

    state = _state(
        thread_directory_memory={str(U): {"30": str(tmp_path)}},
        topic_titles={f"{U}:30": "App"},
        worktree_meta={
            str(U): {
                "31": meta("fix login"),
                "32": meta("y"),
                "33": meta("z", "orphaned"),
            }
        },
        topic_agent_names={f"{U}:32": "my own name"},
    )
    assert _plan(state) == {31: ("🌳 app · fix login", "App 🌳 fix login")}


def test_a_topic_without_a_chat_or_already_new_is_left() -> None:
    state = _state(
        thread_bindings={str(U): {"11": "docker:helper/notes"}},
        window_display_names={"docker:helper/notes": "helper-notes"},
    )
    state["group_chat_ids"] = {}
    assert _plan(state) == {}
    state["group_chat_ids"] = {f"{U}:11": CHAT}
    state["topic_titles"] = {f"{U}:11": "helper ✚ notes"}
    assert _plan(state) == {}


def test_the_rename_command_refuses_while_off(capsys, monkeypatch) -> None:
    monkeypatch.setattr(tt, "INLINE", False)
    assert tt.retitle_main([]) == 1
    assert "off" in capsys.readouterr().out
