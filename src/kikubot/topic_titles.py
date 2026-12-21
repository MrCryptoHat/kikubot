"""Titles of extra-agent topics: «Project ✚ name» and «Project 🌳 task».

A sibling's (➕ button) and a worktree agent's (🌳 button) topic title starts
with its project's topic title, then a mark, then its own part: a client app
groups a project's topics by that left part. Titles made before this put the
mark first («➕ Project-name», «🌳 Project · task»), and a hyphen inside a
project's name made them impossible to split. Both shapes are read; ``INLINE``
says which one new topics get.

The agent's own name (tmux window, ``--name``, /inject) keeps its shape,
«Project-name» and «Project · task»: only the title moved. A title the
owner renamed by hand to neither shape is the owner's label: ``plan_retitles``
leaves it alone.

``plan_retitles`` reads state.json as it is on disk, for ``kikubot
retitle-topics`` (main.py), which renames the topics made before INLINE.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# New topics get «Project ✚ name» / «Project 🌳 task»; False brings back the
# old «➕ Project-name» for new ones. Turned on together with
# `kikubot retitle-topics --apply`, once the client app read the new shape.
INLINE = True

SIBLING_MARK = "✚"  # ✚ HEAVY GREEK CROSS: drawn in the text colour
WORKTREE_MARK = "\U0001f333"  # 🌳
OLD_SIBLING_MARK = "➕"  # ➕: grey, nearly invisible on a dark theme
MAX_TITLE = 128  # Telegram's limit for a topic name

_SIBLING_MARKS = (SIBLING_MARK, OLD_SIBLING_MARK)
_OLD = re.compile(rf"^({OLD_SIBLING_MARK}|{WORKTREE_MARK})️?\s*(.*)$", re.S)
_NEW = re.compile(
    rf"^(.+?)\s+({SIBLING_MARK}|{OLD_SIBLING_MARK}|{WORKTREE_MARK})️?\s+(.+)$",
    re.S,
)


def sibling(project: str, part: str, agent: str) -> str:
    """A new sibling topic's title; ``agent`` is its agent name («P-part»)."""
    title = (
        f"{project} {SIBLING_MARK} {part}" if INLINE else f"{OLD_SIBLING_MARK} {agent}"
    )
    return title[:MAX_TITLE]


def worktree(project: str, task: str, agent: str) -> str:
    """A new worktree topic's title; ``agent`` is its agent name («R · task»)."""
    title = (
        f"{project} {WORKTREE_MARK} {task}" if INLINE else f"{WORKTREE_MARK} {agent}"
    )
    return title[:MAX_TITLE]


def agent_name(title: str) -> str:
    """The agent name a topic title stands for: the title without its mark.

    «➕ P-x» and «P ✚ x» both give «P-x»; «🌳 R · t» and «R 🌳 t» give «R · t».
    Any other title is the name as it is.
    """
    title = title.strip()
    if m := _OLD.match(title):
        return m.group(2).strip()
    if m := _NEW.match(title):
        project, mark, part = m.group(1).strip(), m.group(2), m.group(3).strip()
        return f"{project}-{part}" if mark in _SIBLING_MARKS else f"{project} · {part}"
    return title


def project(title: str) -> str:
    """The project part of a title: the left part of «P ✚ x», else the
    title without a leading mark (an old title can't be split)."""
    title = title.strip()
    if m := _OLD.match(title):
        return m.group(2).strip()
    if m := _NEW.match(title):
        return m.group(1).strip()
    return title


# --- renaming the topics made before INLINE ----------------------------------


@dataclass(frozen=True)
class Retitle:
    """One topic to rename: from the title it should have now, to the new one."""

    user_id: int
    thread_id: int
    chat_id: int
    old: str
    new: str


def plan_retitles(state: dict[str, Any]) -> list[Retitle]:
    """The extra-agent topics whose title is still the old shape, renamed.

    The bot sees a topic's title only when it is set while the bot runs, so
    the current one is taken from what the bot recorded: the title itself,
    else the agent name a rename left, else the title the bot gave it. One
    that doesn't match the old shape for its agent was renamed by the owner
    and is skipped. The project part is the parent topic's recorded title,
    else its agent name.
    """
    titles: dict[str, str] = state.get("topic_titles") or {}
    names: dict[str, str] = state.get("topic_agent_names") or {}
    displays: dict[str, str] = state.get("window_display_names") or {}
    chats: dict[str, int] = state.get("group_chat_ids") or {}
    subs = set(state.get("sub_agent_topics") or [])
    bindings = _per_topic(state.get("thread_bindings"))
    dirs = _per_topic(state.get("thread_directory_memory"))
    metas = _per_topic(state.get("worktree_meta"))
    windows: dict[str, dict] = state.get("window_states") or {}

    def key(u: int, t: int) -> str:
        return f"{u}:{t}"

    def project_of(u: int, t: int | None, fallback: str) -> str:
        if t is None:
            return fallback
        known = titles.get(key(u, t)) or names.get(key(u, t))
        return project(known) if known else fallback

    def cwd(u: int, t: int) -> str:
        if folder := dirs.get((u, t)):
            return folder
        b = bindings.get((u, t))
        return (windows.get(b) or {}).get("cwd", "") if b else ""

    real: dict[str, str] = {}

    def same_dir(a: str, b: str) -> bool:
        """One folder by two paths too: a topic can remember a link to it."""
        if not a or not b:
            return False
        for p in (a, b):
            if p not in real:
                real[p] = os.path.realpath(p)
        return a == b or real[a] == real[b]

    def mains(u: int, folder: str) -> list[int]:
        """Main topics of a folder: neither a sibling nor a worktree."""
        return sorted(
            t
            for (uu, t) in set(bindings) | set(dirs)
            if uu == u
            and key(u, t) not in subs
            and (u, t) not in metas
            and same_dir(cwd(u, t), folder)
        )

    plan: list[tuple[int, int, str, str]] = []

    for (u, t), b in bindings.items():
        if not b.startswith("docker:") or "/" not in b:
            continue
        agent = b[len("docker:") :].split("/", 1)[0]
        display = displays.get(b, "")
        old = titles.get(key(u, t)) or (
            display if _OLD.match(display) else f"{OLD_SIBLING_MARK} {display}"
        )
        part = _old_part(old, OLD_SIBLING_MARK, f"{agent}-")
        if part:
            parent = next(
                (
                    pt
                    for (pu, pt), pb in bindings.items()
                    if pu == u and pb == f"docker:{agent}"
                ),
                None,
            )
            plan.append(
                (u, t, old, f"{project_of(u, parent, agent)} {SIBLING_MARK} {part}")
            )

    for k in subs:
        u, t = (int(x) for x in k.split(":"))
        if bindings.get((u, t), "").startswith("docker:"):
            continue  # a container sibling: above
        name = names.get(k, "")
        old = titles.get(k) or f"{OLD_SIBLING_MARK} {name}"
        best: tuple[str, int] | None = None
        for pt in mains(u, cwd(u, t)):
            pb = bindings.get((u, pt))
            pname = (
                names.get(key(u, pt))
                or (displays.get(pb, "") if pb else "")
                or (Path(cwd(u, pt)).name)
            )
            if _old_part(old, OLD_SIBLING_MARK, f"{pname}-") and (
                best is None or len(pname) > len(best[0])
            ):
                best = (pname, pt)
        if best is not None:
            part = _old_part(old, OLD_SIBLING_MARK, f"{best[0]}-")
            new = f"{project_of(u, best[1], best[0])} {SIBLING_MARK} {part}"
            plan.append((u, t, old, new))

    for (u, t), meta in metas.items():
        if not isinstance(meta, dict) or meta.get("status", "active") != "active":
            continue
        repo_name, task = meta.get("repo_name", ""), meta.get("task_title", "")
        agent = f"{repo_name} · {task}"
        old = (
            titles.get(key(u, t)) or f"{WORKTREE_MARK} {names.get(key(u, t)) or agent}"
        )
        if _old_part(old, WORKTREE_MARK, "") != agent:
            continue
        parents = mains(u, meta.get("repo", ""))
        parent = parents[0] if len(parents) == 1 else None
        plan.append(
            (u, t, old, f"{project_of(u, parent, repo_name)} {WORKTREE_MARK} {task}")
        )

    out = []
    for u, t, old, new in sorted(plan, key=lambda p: (p[0], p[1])):
        chat = chats.get(key(u, t))
        new = new[:MAX_TITLE]
        if chat is not None and new != old:
            out.append(Retitle(u, t, int(chat), old, new))
    return out


def _old_part(title: str, mark: str, prefix: str) -> str:
    """What follows ``mark`` + ``prefix`` in an old-shape title, else ""."""
    m = _OLD.match(title.strip())
    if not m or m.group(1) != mark:
        return ""
    rest = m.group(2).strip()
    return rest[len(prefix) :].strip() if rest.startswith(prefix) else ""


def _per_topic(raw: Any) -> dict[tuple[int, int], Any]:
    """``{user: {thread: x}}`` from state.json, keyed by (user, thread)."""
    out: dict[tuple[int, int], Any] = {}
    for u, per in (raw or {}).items():
        for t, value in (per or {}).items():
            try:
                out[(int(u), int(t))] = value
            except ValueError:
                continue
    return out


# Telegram allows a group about 20 messages a minute, and a rename posts one.
_RENAME_GAP_SEC = 3.5


def retitle_main(argv: list[str]) -> int:
    """`kikubot retitle-topics [--apply]`: list (or make) the renames.

    Runs beside the bot and only reads state.json: the bot owns it. A title
    the bot gives is not reported back to it, so the bot keeps the old one
    on record; it is read only as a project name, which both shapes give.
    """
    import asyncio
    import json

    from telegram import Bot

    from .config import config

    apply = "--apply" in argv
    if not INLINE:
        print("New titles are off (topic_titles.INLINE): nothing to rename to.")
        return 1
    try:
        state = json.loads(config.state_file.read_text())
    except (OSError, ValueError) as e:
        print(f"Can't read {config.state_file}: {e}")
        return 1
    plan = plan_retitles(state)
    for r in plan:
        print(f"{r.thread_id}: {r.old} → {r.new}")
    if not plan:
        print("Nothing to rename.")
        return 0
    if not apply:
        print(f"{len(plan)} topic(s). Run with --apply to rename them.")
        return 0

    async def run() -> int:
        failed = 0
        async with Bot(config.telegram_bot_token) as bot:
            for i, r in enumerate(plan):
                if i:
                    await asyncio.sleep(_RENAME_GAP_SEC)
                try:
                    await bot.edit_forum_topic(
                        chat_id=r.chat_id, message_thread_id=r.thread_id, name=r.new
                    )
                except Exception as e:  # noqa: BLE001 — report, go on
                    failed += 1
                    print(f"{r.thread_id}: not renamed: {e}")
                else:
                    print(f"{r.thread_id}: renamed")
        return 1 if failed else 0

    return asyncio.run(run())
