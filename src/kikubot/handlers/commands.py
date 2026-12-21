"""Command handlers — /start, /history, /screenshot, /esc, /unbind, /status, /restart, /voice.

Also handles topic lifecycle events (close, edit, rename) and
forwarding unknown /commands to Claude Code via tmux.
"""

import asyncio
import io
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from telegram import (
    Bot,
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeDefault,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ChatAction, KeyboardButtonStyle
from telegram.error import BadRequest
from telegram.ext import ContextTypes
from telegram.helpers import escape_markdown

from typing import Literal

from . import (
    effective_user,
    get_thread_id,
    is_user_allowed,
    not_authorized_text,
    pane_cache,
)
from .callback_data import (
    CB_CMD_CANCEL,
    CB_CMD_CLEAR,
    CB_CMD_COMPACT,
    CB_CMD_CONTEXT,
    CB_CMD_EFFORT,
    CB_CMD_FRESH,
    CB_CMD_KILL,
    CB_CMD_MCP,
    CB_CMD_MODE_CYCLE,
    CB_CMD_MODEL,
    CB_CMD_REFRESH,
    CB_CMD_RESTART,
    CB_CMD_RESUME,
    CB_CMD_TAB,
    CB_CMD_WIPE_INPUT,
    CALLBACK_WID_MAX,
    CB_AGENT_DEL,
    CB_KEYS_PREFIX,
    CB_SIB_NEW,
    CB_STATUS_REFRESH,
    CB_WT_DEL,
    CB_WT_NEW,
)
from .cleanup import clear_topic_state
from .directory_browser import (
    PICKER_RUNTIME_KEY,
    SESSIONS_KEY,
    STATE_KEY,
    STATE_SELECTING_SESSION,
    build_session_picker,
    clear_browse_state,
    clear_session_picker_state,
    sessions_for_topic,
)
from .message_sender import PARSE_MODE, safe_reply
from ..screenshot import text_to_image
from ..config import config
from ..docker_driver import docker_driver
from .. import plugins, topic_titles
from ..i18n import tr
from ..runtimes import default_runtime, get_runtime
from ..session import TOPIC_ROLE_MAX_CHARS, session_manager
from ..terminal_parser import is_interactive_ui
from ..tmux_manager import tmux_manager
from ..transcript_parser import TranscriptParser
from ..voice import providers as voice_providers

logger = logging.getLogger(__name__)

# Whitelist for the /status "User services" block: only these systemd --user
# units are shown (everything else — dbus, pipewire, … — is noise). Host-
# specific, so it comes from env (KIKUBOT_STATUS_SERVICES="a,b,c"); empty = the
# section is omitted.
STATUS_USER_SERVICES_WHITELIST = {
    s.strip() for s in os.getenv("KIKUBOT_STATUS_SERVICES", "").split(",") if s.strip()
}

# Canonical weekday index for cron dow tokens: Monday=0 … Sunday=6. The
# rendered label comes from the i18n catalog (commands.cron_wd_<i>) at
# format time, so /status weekday groups follow the active UI language.
_CRON_DOW_CANON = {
    "1": 0,
    "2": 1,
    "3": 2,
    "4": 3,
    "5": 4,
    "6": 5,
    "0": 6,
    "7": 6,
}


def _cron_parse_line(line: str) -> tuple[str, str] | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("@"):
        parts = line.split(None, 1)
        if len(parts) != 2:
            return None
        return parts[0], parts[1]
    parts = line.split(None, 5)
    if len(parts) != 6:
        return None
    return " ".join(parts[:5]), parts[5]


def _cron_script_name(command: str) -> str:
    cmd = re.sub(r"\s*2>&1", "", command)
    cmd = re.sub(r"\s*>>?\s*\S+", "", cmd)
    # Skip prefixes like "sleep 45 &&" — take the last chained segment
    cmd = cmd.split("&&")[-1].strip()
    m = re.match(r"(\S+?/\S+)(?:\s+(\S+))?", cmd)
    if not m:
        return cmd[:30] or "?"
    script = os.path.basename(m.group(1))
    arg = m.group(2)
    if arg and not arg.startswith(("-", '"', "'", ">")):
        return f"{script} {arg}"
    return script


def _cron_parse_crontab(text: str) -> list[tuple[str, str, str | None]]:
    """Parse crontab text, attaching `# desc: ...` comments to the next entry.

    Returns list of (schedule_raw, command, description_or_None). A blank
    line between a desc comment and an entry clears the pending desc.
    """
    entries: list[tuple[str, str, str | None]] = []
    pending_desc: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            pending_desc = None
            continue
        if line.startswith("#"):
            body = line.lstrip("#").strip()
            low = body.lower()
            if low.startswith("desc:"):
                pending_desc = body[5:].strip()
            elif low.startswith("description:"):
                pending_desc = body[12:].strip()
            continue
        parsed = _cron_parse_line(line)
        if parsed:
            schedule, command = parsed
            entries.append((schedule, command, pending_desc))
            pending_desc = None
    return entries


def _tree_list(items: list[str], indent: str = " ") -> list[str]:
    """Render items as ├-prefixed lines (last one └). Returns empty list for empty input."""
    n = len(items)
    return [f"{indent}{'└' if i == n - 1 else '├'} {it}" for i, it in enumerate(items)]


# Cron classification — group/sort_key/time_label/desc/weekday_index.
# Groups: "daily" (fires at fixed time(s) every day), "weekly" (specific
# weekday — grouped further, index Monday=0…Sunday=6), "interval" (every N
# min/hour regardless of date), "boot" (@reboot). Fallback is "interval"
# with the raw expression as the label so we don't silently lose
# unparseable entries.
def _classify_cron(
    schedule_raw: str, command: str, desc: str | None
) -> tuple[str, tuple, str, str, int | None]:
    label_desc = desc if desc else _cron_script_name(command)
    if schedule_raw.startswith("@reboot"):
        return ("boot", (0,), "", label_desc, None)
    parts = schedule_raw.split()
    if len(parts) != 5:
        return ("interval", (10**9,), schedule_raw, label_desc, None)
    m, h, dom, mon, dow = parts
    all_dates_stars = dom == "*" and mon == "*" and dow == "*"

    # Interval — every N minutes within any hour, every day.
    if m.startswith("*/") and h == "*" and all_dates_stars:
        try:
            n = int(m[2:])
        except ValueError:
            return ("interval", (10**9,), schedule_raw, label_desc, None)
        return ("interval", (n,), tr("commands.cron_label_min", n=n), label_desc, None)

    # Interval — specific minute, every hour. Label as "1h (:MM)".
    if m.isdigit() and h == "*" and all_dates_stars:
        return (
            "interval",
            (60, int(m)),
            tr("commands.cron_label_hourly", mm=m.zfill(2)),
            label_desc,
            None,
        )

    # Daily multi-time — specific minute, hour=*/N. Enumerate first two
    # fire-times then "…" plus interval annotation, so users see *when*
    # without scrolling through 12 entries.
    if m.isdigit() and h.startswith("*/") and all_dates_stars:
        try:
            step = int(h[2:])
        except ValueError:
            return ("interval", (10**9,), schedule_raw, label_desc, None)
        if step < 1:
            return ("interval", (10**9,), schedule_raw, label_desc, None)
        mm = int(m)
        times = [f"{hh:02d}:{mm:02d}" for hh in range(0, 24, step)]
        if len(times) == 1:
            label = times[0]
        elif len(times) == 2:
            label = ",".join(times)
        else:
            label = tr("commands.cron_label_every_h", t1=times[0], t2=times[1], n=step)
        first_h = int(times[0].split(":")[0])
        return ("daily", (first_h, mm), label, label_desc, None)

    # Daily single-time.
    if m.isdigit() and h.isdigit() and all_dates_stars:
        return (
            "daily",
            (int(h), int(m)),
            f"{h.zfill(2)}:{m.zfill(2)}",
            label_desc,
            None,
        )

    # Weekly — specific dow.
    if (
        m.isdigit()
        and h.isdigit()
        and dom == "*"
        and mon == "*"
        and dow in _CRON_DOW_CANON
    ):
        return (
            "weekly",
            (int(h), int(m)),
            f"{h.zfill(2)}:{m.zfill(2)}",
            label_desc,
            _CRON_DOW_CANON[dow],
        )

    # Anything else — keep visible but in interval group with raw expr.
    return ("interval", (10**9, schedule_raw), schedule_raw, label_desc, None)


def _format_cron_groups(
    entries: list[tuple[str, str, str | None]],
) -> list[str]:
    """Render cron entries as grouped subsections. Returns lines without the
    parent section header, ready to drop inside the expandable blockquote."""
    classified = [_classify_cron(s, c, d) for (s, c, d) in entries]

    daily: list[tuple[tuple, str, str]] = []
    weekly_by_wd: dict[int, list[tuple[tuple, str, str]]] = {}
    interval: list[tuple[tuple, str, str]] = []
    boot: list[str] = []
    for g, k, lbl, desc, wd in classified:
        if g == "daily":
            daily.append((k, lbl, desc))
        elif g == "weekly" and wd is not None:
            weekly_by_wd.setdefault(wd, []).append((k, lbl, desc))
        elif g == "interval":
            interval.append((k, lbl, desc))
        elif g == "boot":
            boot.append(desc)

    daily.sort(key=lambda t: t[0])
    interval.sort(key=lambda t: t[0])
    for items in weekly_by_wd.values():
        items.sort(key=lambda t: t[0])

    out: list[str] = []
    if daily:
        out.append(tr("commands.cron_daily"))
        out.extend(_tree_list([f"{lbl} — {desc}" for (_, lbl, desc) in daily], "  "))
    for wd in range(7):
        if wd in weekly_by_wd:
            out.append(tr("commands.cron_weekly", wd=tr(f"commands.cron_wd_{wd}")))
            out.extend(
                _tree_list(
                    [f"{lbl} — {desc}" for (_, lbl, desc) in weekly_by_wd[wd]],
                    "  ",
                )
            )
    if interval:
        out.append(tr("commands.cron_interval"))
        out.extend(_tree_list([f"{lbl} — {desc}" for (_, lbl, desc) in interval], "  "))
    if boot:
        out.append(tr("commands.cron_boot"))
        out.extend(_tree_list(boot, "  "))
    return out


def pending_menu_removal(
    user_id: int, thread_id: int | None
) -> ReplyKeyboardRemove | None:
    """A ReplyKeyboardRemove iff this topic may still hold the old menu keyboard.

    The bottom menu (🖥️ Server / 👾 Agent) is gone: Telegram opened it by
    itself, on entering the topic or after every sent message depending on
    ``is_persistent``, and the owner wanted neither. /agent and /server lead
    the command list instead. A keyboard stays until a message removes it, so
    the first message kikubot posts into such a topic carries this (agent
    replies, reaction-confirm notices); callers ``mark_menu_cleared`` once it
    is out.
    """
    if not session_manager.menu_needs_clearing(user_id, thread_id):
        return None
    return ReplyKeyboardRemove()


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A real /help — the first thing a new user asks the bot.

    Registered BEFORE the forward-everything-else command handler: without
    it /help would be typed into the agent's terminal (bound topic) or
    answered with a useless "no session" error (unbound/private chat).
    """
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        if update.message:
            await safe_reply(
                update.message,
                not_authorized_text(user.id if user else None),
            )
        return
    if not update.message:
        return
    await safe_reply(update.message, tr("bot.help"))


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        if update.message:
            await safe_reply(
                update.message,
                not_authorized_text(user.id if user else None),
            )
        return

    clear_browse_state(context.user_data)

    if update.message:
        # In a DM the "create a topic" welcome is impossible advice — a
        # friend's first tap after BotFather lands here, so walk them
        # through the group setup instead.
        chat = update.effective_chat
        in_private = chat is not None and chat.type == "private"
        text = tr("bot.private_start") if in_private else tr("bot.start_welcome")
        if chat is not None and chat.type in ("group", "supergroup"):
            # /start is the one signal that reaches the bot even without admin
            # rights (privacy mode blocks plain group messages) — so it's the
            # only place the two group-setup traps can be detected and
            # explained instead of greeting into silence.
            try:
                me = await chat.get_member(context.bot.id)
                is_admin = me.status in ("administrator", "creator")
            except Exception:
                is_admin = True  # can't verify — don't nag on a false alarm
            if not is_admin:
                text = tr("bot.make_me_admin")
            elif not getattr(chat, "is_forum", False):
                text = tr("bot.enable_topics_hint")
        await safe_reply(update.message, text)


async def bind_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bind the current topic to a docker agent: ``/bind <agent-name>``.

    Tmux agents have the directory-browser flow for binding; docker
    agents don't have a "directory" — they're long-lived containers —
    so this is the deliberate entry point. Adds ``docker:<name>`` to
    thread_bindings and names the topic after the agent.

    ``/bind <agent>/<slug>`` (or the topic spelling ``<agent>-<slug>``)
    reattaches a known sub-agent ``docker:<agent>/<slug>`` — the only UI
    way back for a ➕ topic that lost its binding.
    """
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    thread_id = get_thread_id(update)
    if thread_id is None:
        await safe_reply(update.message, tr("common.topics_only"))
        return

    args = (context.args or []) if context else []
    if not args:
        await safe_reply(
            update.message,
            tr("commands.bind_usage"),
        )
        return

    agent_name = args[0].strip()
    if not config.docker_agents_enabled:
        await safe_reply(update.message, tr("commands.docker_disabled"))
        return
    agent = config.get_docker_agent(agent_name)
    sub_binding = None if agent else session_manager.find_sub_agent_binding(agent_name)
    if sub_binding:
        # A sub-agent (➕) — reattach the topic to it, e.g. after it lost its
        # binding. One sub serves one topic: a second binding would mirror
        # every reply into both.
        owner = next(
            (
                (uid, tid)
                for uid, tid, value in session_manager.iter_thread_bindings()
                if value == sub_binding
            ),
            None,
        )
        display = session_manager.get_display_name(sub_binding)
        if owner and owner != (user.id, thread_id):
            await safe_reply(update.message, tr("commands.bind_taken", name=display))
            return
        # No window_name: a sub's display name is kikubot's own, already stored.
        session_manager.bind_thread(user.id, thread_id, sub_binding)
        if update.effective_chat and update.effective_chat.id != user.id:
            session_manager.set_group_chat_id(
                user.id, thread_id, update.effective_chat.id
            )
        await safe_reply(update.message, tr("commands.bind_done", name=display))
        return
    if not agent:
        available = ", ".join(a.name for a in config.docker_agents) or tr(
            "commands.none_paren"
        )
        await safe_reply(
            update.message,
            tr("commands.agent_not_configured", name=agent_name, available=available),
        )
        return

    # agent.name, not the user's spelling: get_docker_agent matches
    # case-insensitively ("Assistant" from a phone keyboard), but every
    # session_map key and route is the canonical lowercase binding value —
    # a user-cased binding would silently break inbound delivery.
    session_manager.bind_thread(
        user.id,
        thread_id,
        f"docker:{agent.name}",
        window_name=agent.name,
    )
    # Remember the group chat_id so outbound messages land in this topic.
    if update.effective_chat and update.effective_chat.id != user.id:
        session_manager.set_group_chat_id(user.id, thread_id, update.effective_chat.id)
    await safe_reply(update.message, tr("commands.bind_done", name=agent.name))


async def voice_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Toggle voice mode (TTS) for the current topic."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    thread_id = get_thread_id(update)
    if thread_id is None:
        await safe_reply(update.message, tr("common.topics_only"))
        return

    if voice_providers.get_active_provider() is None:
        await safe_reply(
            update.message,
            tr("commands.voice_no_provider"),
        )
        return

    enabled = session_manager.toggle_voice_mode(user.id, thread_id)
    if enabled:
        # Turning voice on is the user's explicit "I've looked, go again"
        # after a safety stop. The daily spending limit is NOT reset.
        session_manager.voice_budget_clear_trip()
        await safe_reply(update.message, tr("commands.voice_on"))
    else:
        await safe_reply(update.message, tr("commands.voice_off"))


async def react_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Toggle reaction-ack: bot marks an ingested message with 👀 (global)."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    enabled = session_manager.toggle_reaction_ack()
    if enabled:
        await safe_reply(
            update.message,
            tr("commands.react_on"),
        )
    else:
        await safe_reply(update.message, tr("commands.react_off"))


async def tables_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Toggle table delivery: native Telegram tables vs screenshots (global)."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    style = session_manager.toggle_table_style()
    key = "commands.tables_rich" if style == "rich" else "commands.tables_image"
    await safe_reply(update.message, tr(key))


def build_bot_commands() -> list[BotCommand]:
    """The /command menu published to Telegram.

    Descriptions come from the catalog (`cmd.*`), so a label change is a
    catalog edit — keep this list in sync with the CommandHandler
    registrations in bot.py.
    """
    # /agent and /server come first: typing "/" in a topic is the way to the
    # panel and the summary (no bottom menu, and no "/" button in forum topics
    # on iOS). Their aliases /commands, /screenshot, /menu and /status still
    # work but are deliberately NOT published — an alias row is noise in the
    # list new users read as a feature map.
    return [
        BotCommand("agent", tr("cmd.agent")),
        BotCommand("server", tr("cmd.server")),
        BotCommand("help", tr("cmd.help")),
        BotCommand("start", tr("cmd.start")),
        BotCommand("restart", tr("cmd.restart")),
        BotCommand("esc", tr("cmd.esc")),
        BotCommand("kill", tr("cmd.kill")),
        BotCommand("voice", tr("cmd.voice")),
        BotCommand("react", tr("cmd.react")),
        BotCommand("tables", tr("cmd.tables")),
        BotCommand("diff", tr("cmd.diff")),
        BotCommand("sibling", tr("cmd.sibling")),
        BotCommand("worktree", tr("cmd.worktree")),
        BotCommand("bgtask", tr("cmd.bgtask")),
        BotCommand("delete", tr("cmd.delete")),
        BotCommand("pin", tr("cmd.pin")),
        BotCommand("role", tr("cmd.role")),
        *plugins.bot_commands(),
    ]


async def apply_bot_commands(bot: Bot) -> None:
    """Publish the localized /command menu to Telegram (default + group scopes)."""
    plugins.register_i18n()
    cmds = build_bot_commands()
    await bot.set_my_commands(cmds, scope=BotCommandScopeDefault())
    await bot.set_my_commands(cmds, scope=BotCommandScopeAllGroupChats())


async def sibling_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/sibling — one more agent on this topic's files (the panel's ➕)."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id) or not update.message:
        return
    thread_id = get_thread_id(update)
    wid = session_manager.resolve_window_for_thread(user.id, thread_id)
    if not wid:
        await safe_reply(update.message, tr("commands.no_session_in_topic"))
        return
    if not session_manager.can_offer_sibling(wid):
        await safe_reply(update.message, tr("sib.no_parent"))
        return
    from .siblings import ask_sibling_name

    await ask_sibling_name(context, user.id, thread_id, wid)


async def worktree_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/worktree — an agent on its own branch of this project (the panel's 🌳)."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id) or not update.message:
        return
    thread_id = get_thread_id(update)
    wid = session_manager.resolve_window_for_thread(user.id, thread_id)
    if not wid:
        await safe_reply(update.message, tr("commands.no_session_in_topic"))
        return
    from .worktrees import ask_worktree_task, worktree_refusal

    if not session_manager.can_offer_worktree(wid):
        await safe_reply(update.message, tr("wt.no_project"))
        return
    refusal = worktree_refusal(user.id, thread_id, wid)
    if refusal:
        await safe_reply(update.message, refusal)
        return
    await ask_worktree_task(context, user.id, thread_id, wid)


async def delete_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/delete — remove this extra agent with its topic (the panel's 🗑).

    The same confirm as the panel's, as a message of its own; the same
    scope too: a 🌳 worktree topic (its guard weighs unmerged work, and it
    works with the agent stopped) or a ➕ sibling. A main topic is refused.
    """
    user = effective_user(update)
    if not user or not is_user_allowed(user.id) or not update.message:
        return
    thread_id = get_thread_id(update)
    if thread_id is None:
        await safe_reply(update.message, tr("wt.not_in_topic"))
        return
    wid = session_manager.resolve_window_for_thread(user.id, thread_id) or ""
    from .worktrees import delete_offer as worktree_offer

    offer = await worktree_offer(user.id, thread_id, wid)
    if offer is None:
        if not wid:
            await safe_reply(update.message, tr("commands.no_session_in_topic"))
            return
        if not session_manager.can_delete_agent(wid):
            await safe_reply(update.message, tr("agentdel.main_topic"))
            return
        from .agent_delete import delete_offer

        offer = delete_offer(context, thread_id, wid)
    text, keyboard = offer
    # Plain text, like the panel caption it mirrors.
    await update.message.reply_text(text, reply_markup=keyboard)


# Agent-directed (English, outside i18n): how a live agent hears of a change
# the hook would otherwise bring only at its next start.
_ROLE_SET_NOTE = (
    "[kikubot] The user set standing instructions for this topic (/role). "
    "Follow them from now on; every new session in this topic gets them too:"
)
_ROLE_CLEARED_NOTE = (
    "[kikubot] The user removed this topic's standing instructions (/role); "
    "they no longer apply."
)


async def role_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/role — the topic's standing instructions for whatever agent runs in it.

    ``/role`` shows them, ``/role <text>`` sets them, ``/role off`` removes
    them. They are kept per topic, not per session: the SessionStart hook
    hands them to every Claude session the topic starts, resumes, clears or
    compacts (hook._topic_role; a container's hook reads them from the file
    session._sync_docker_roles writes). A live agent is told at once, as a message
    — the hook would reach it only at its next start — unless a dialog is
    open, where the message would become its answer.
    """
    user = effective_user(update)
    if not user or not is_user_allowed(user.id) or not update.message:
        return
    thread_id = get_thread_id(update)
    if thread_id is None:
        await safe_reply(update.message, tr("common.topics_only"))
        return
    wid = session_manager.resolve_window_for_thread(user.id, thread_id) or ""

    # The raw text, not context.args: those are split on whitespace and would
    # lose the line breaks of a role written as a list.
    parts = (update.message.text or "").split(None, 1)
    text = parts[1].strip() if len(parts) > 1 else ""
    if not text:
        current = session_manager.get_topic_role(user.id, thread_id)
        if current:
            await safe_reply(update.message, tr("role.current", role=current))
        else:
            await safe_reply(update.message, tr("role.none"))
        return
    if text.lower() == "off":
        if not session_manager.get_topic_role(user.id, thread_id):
            await safe_reply(update.message, tr("role.none"))
            return
        session_manager.set_topic_role(user.id, thread_id, "")
        note, saved_key = _ROLE_CLEARED_NOTE, "role.cleared"
    else:
        if len(text) > TOPIC_ROLE_MAX_CHARS:
            await safe_reply(
                update.message,
                tr("role.too_long", n=len(text), max=TOPIC_ROLE_MAX_CHARS),
            )
            return
        session_manager.set_topic_role(user.id, thread_id, text)
        note, saved_key = f"{_ROLE_SET_NOTE}\n\n{text}", "role.saved"

    rt = get_runtime(
        session_manager.window_runtime(wid)
        if wid
        else session_manager.get_remembered_runtime(user.id, thread_id) or "claude"
    )
    reply = tr(saved_key)
    if wid:
        # Typed as a plain message, and only into the prompt box: with a
        # dialog open the note would become its answer.
        pane = await session_manager.capture_pane(wid)
        told = pane is not None and not is_interactive_ui(pane)
        if told:
            told, _ = await session_manager.send_to_window(wid, note)
        reply = tr(f"{saved_key}_told" if told else f"{saved_key}_later")
    if saved_key == "role.saved" and not rt.uses_session_map:
        reply = f"{reply}\n{tr('role.no_hook', agent=rt.display_name)}"
    await safe_reply(update.message, reply)


async def bgtask_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/bgtask — send the agent's running tool to the background (Ctrl+B).

    Not the CLI's own /background (/bg): that detaches the whole session from
    its terminal and leaves the pane at the shell. Ctrl+B only while a turn
    runs and no dialog waits: idle it has nothing to move, and in a dialog
    the key would land in the dialog.
    """
    user = effective_user(update)
    if not user or not is_user_allowed(user.id) or not update.message:
        return
    thread_id = get_thread_id(update)
    wid = session_manager.resolve_window_for_thread(user.id, thread_id)
    if not wid:
        await safe_reply(update.message, tr("commands.no_session_in_topic"))
        return
    name = session_manager.get_display_name(wid)
    if not session_manager.agent_supports(wid, "background"):
        await safe_reply(update.message, tr("bgtask.unsupported", name=name))
        return
    from .agent_restart import is_restarting

    if is_restarting(wid):
        await safe_reply(update.message, tr("restart.in_progress", name=name))
        return
    pane = await session_manager.capture_pane(wid)
    if pane is None:
        await safe_reply(update.message, tr("cb.agent_screen_unreadable"))
        return
    if is_interactive_ui(pane):
        await safe_reply(update.message, tr("cb.agent_dialog_answer_first"))
        return
    if not session_manager.is_agent_working(wid, pane):
        await safe_reply(update.message, tr("bgtask.nothing_running", name=name))
        return
    if not await session_manager.send_keys(wid, "C-b", enter=False, literal=False):
        await safe_reply(update.message, tr("cb.agent_unavailable"))
        return
    await safe_reply(update.message, tr("bgtask.sent", name=name))


async def diff_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Toggle diff-screenshot mode for the current topic (/diff)."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    thread_id = get_thread_id(update)
    if thread_id is None:
        await safe_reply(update.message, tr("common.topics_only"))
        return

    from .diff_view import prime, reset

    wid = session_manager.resolve_window_for_thread(user.id, thread_id)
    enabled = session_manager.toggle_diff_mode(user.id, thread_id)
    if enabled:
        # Mark diffs already on screen as seen, so turning /diff on doesn't
        # dump the existing backlog — only edits from here on get sent.
        if wid:
            await prime(wid)
        await safe_reply(
            update.message,
            tr("commands.diff_on"),
        )
    else:
        if wid:
            reset(wid)
        await safe_reply(update.message, tr("commands.diff_off"))


async def pin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Toggle task-pin mode for the current topic (/pin).

    When on, a long user message sent to an idle agent (a new task, not a
    mid-turn follow-up) gets pinned in the topic — the pinned list becomes
    the topic's task history. Logic in handlers/task_pin.py.
    """
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    thread_id = get_thread_id(update)
    if thread_id is None:
        await safe_reply(update.message, tr("common.topics_only"))
        return

    enabled = session_manager.toggle_pin_mode(user.id, thread_id)
    if enabled:
        await safe_reply(
            update.message,
            tr("commands.pin_on", n=config.pin_tasks_min_chars),
        )
    else:
        await safe_reply(update.message, tr("commands.pin_off"))


async def screenshot_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Backward-compat alias for /commands — opens the unified agent panel.

    Historically `/screenshot` sent a bare photo with only nav keys
    attached. The new panel folds both flows (nav keys + agent actions)
    into one screen with tabs, so the two slash commands now resolve to
    the same UI.
    """
    await commands_command(update, context)


async def esc_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Interrupt the agent with its runtime's interrupt keys.

    Claude Code: Escape (agent turn) + Ctrl-C (running bash command). Codex:
    Escape only — an idle Ctrl-C arms its TUI quit sequence, so the trailing
    press must not be sent (``AgentRuntime.interrupt_keys``).
    """
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    thread_id = get_thread_id(update)
    wid = session_manager.resolve_window_for_thread(user.id, thread_id)
    if not wid:
        await safe_reply(update.message, tr("commands.no_session_in_topic"))
        return

    from .agent_restart import is_restarting

    if is_restarting(wid):
        # Its keys would land on the relaunch line or the booting CLI.
        await safe_reply(
            update.message,
            tr("restart.in_progress", name=session_manager.get_display_name(wid)),
        )
        return
    keys = get_runtime(session_manager.window_runtime(wid)).interrupt_keys
    if session_manager._is_docker_binding(wid):
        target = session_manager.resolve_docker_target(wid)
        if not target or not await docker_driver.is_container_alive(
            target.agent.container
        ):
            await safe_reply(update.message, tr("commands.container_not_running"))
            return
        for i, key in enumerate(keys):
            if i:
                await asyncio.sleep(0.1)
            await docker_driver.send_keys(
                target.agent.container,
                key,
                enter=False,
                literal=False,
                session=target.tmux_session,
            )
    else:
        w = await tmux_manager.find_window_by_id(wid)
        if not w:
            display = session_manager.get_display_name(wid)
            await safe_reply(
                update.message, tr("commands.window_not_exist", name=display)
            )
            return
        for i, key in enumerate(keys):
            if i:
                await asyncio.sleep(0.1)
            await tmux_manager.send_keys(w.window_id, key, enter=False, literal=False)

    await safe_reply(update.message, tr("commands.interrupted"))


async def kill_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Kill the agent for this topic — tmux window or container's tmux session."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    thread_id = get_thread_id(update)
    if thread_id is None:
        await safe_reply(update.message, tr("commands.only_in_topic"))
        return

    wid = session_manager.get_window_for_thread(user.id, thread_id)
    if not wid:
        await safe_reply(update.message, tr("commands.no_session_in_topic"))
        return

    display = session_manager.get_display_name(wid)
    if session_manager._is_docker_binding(wid):
        # The same deliberate stop as the panel's ⏹: the in-container session
        # ends, the stop is recorded (auto-resume leaves it down), and the
        # topic keeps its binding, so /restart or a message brings it back.
        # Unbinding here stranded the topic: nothing could restart it.
        if not await session_manager.stop_docker_agent(wid):
            await safe_reply(update.message, tr("cb.kill_failed"))
            return
        logger.info(
            "Kill command: stopped %s (user=%d, thread=%d)", wid, user.id, thread_id
        )
        await safe_reply(update.message, tr("cb.session_ended_docker", display=display))
        return
    else:
        w = await tmux_manager.find_window_by_id(wid)
        if w:
            await tmux_manager.kill_window(w.window_id)
            logger.info(
                "Kill command: killed window %s (user=%d, thread=%d)",
                display,
                user.id,
                thread_id,
            )
    session_manager.unbind_thread(user.id, thread_id)
    # Ending the session on purpose also forgets which CLI ran here, so the
    # next launch in this topic offers the agent picker instead of silently
    # relaunching the same runtime (the folder memory stays).
    session_manager.forget_thread_runtime(user.id, thread_id)
    await clear_topic_state(user.id, thread_id, context.bot, context.user_data)
    await safe_reply(update.message, tr("commands.agent_killed", name=display))


def _progress_bar(pct: float, width: int = 10) -> str:
    """Render a Unicode progress bar of N segments for a 0-100% value."""
    filled = round(min(max(pct, 0), 100) / 100 * width)
    return "█" * filled + "░" * (width - filled)


def _threshold_emoji(pct: float) -> str:
    """Traffic-light emoji for a percent value (≤80 ok, ≤95 warn, else crit)."""
    if pct >= 95:
        return "🔴"
    if pct >= 80:
        return "🟡"
    return "🟢"


def _cron_daemon_active() -> bool | None:
    """Is the cron daemon running? None when the host can't tell us.

    Only systemd answers this cheaply, and only where it exists. macOS runs
    cron as an on-demand launchd job, so `systemctl` is simply absent —
    treating that failure as "stopped" put a permanent red 🔴 and a
    "cron stopped" warning in /status on every Mac with a crontab.
    """
    if shutil.which("systemctl") is None:
        return None
    try:
        return (
            subprocess.run(
                ["systemctl", "is-active", "cron"],
                capture_output=True,
                text=True,
                timeout=3,
            ).stdout.strip()
            == "active"
        )
    except Exception:
        return None


def _human_bytes(n: float) -> str:
    """Byte count as a short human string ('477G', '3.6T') — `df -h` shape."""
    for unit in ("B", "K", "M", "G"):
        if abs(n) < 1024:
            return f"{n:.0f}{unit}" if unit in ("B", "K") else f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}T"


def _read_memory_bytes() -> tuple[int, int] | None:
    """``(used, total)`` RAM in bytes, or None where no source is readable.

    Linux reads /proc/meminfo directly — `free -b` is a formatting layer over
    the same file and its column positions have shifted between procps
    releases. "Used" is total - available (available, not free: page cache is
    reclaimable, and counting it as used reports ~95% on every healthy box).

    macOS has neither /proc nor `free`, which is why the RAM row silently
    vanished from /status there. Total comes from `sysctl hw.memsize`; used is
    (active + wired + compressed) pages, the same three buckets Activity
    Monitor adds up for "Memory Used".
    """
    try:
        meminfo: dict[str, int] = {}
        with open("/proc/meminfo") as f:
            for line in f:
                key, _, rest = line.partition(":")
                parts = rest.split()
                if parts:
                    meminfo[key] = int(parts[0]) * 1024  # values are in kB
        total = meminfo.get("MemTotal", 0)
        available = meminfo.get("MemAvailable")
        if total and available is not None:
            return total - available, total
    except Exception:
        pass
    try:
        total = int(
            subprocess.run(
                ["sysctl", "-n", "hw.memsize"],
                capture_output=True,
                text=True,
                timeout=3,
            ).stdout.strip()
        )
        vm = subprocess.run(
            ["vm_stat"], capture_output=True, text=True, timeout=3
        ).stdout
        page_size = 4096
        m = re.search(r"page size of (\d+) bytes", vm)
        if m:
            page_size = int(m.group(1))
        pages = 0
        for label in (
            r"Pages active",
            r"Pages wired down",
            r"Pages occupied by compressor",
        ):
            m = re.search(rf"^{label}:\s+(\d+)\.", vm, re.M)
            if m:
                pages += int(m.group(1))
        if total and pages:
            return min(pages * page_size, total), total
    except Exception:
        pass
    return None


def _read_uptime_seconds() -> float | None:
    """Host uptime in seconds, or None where neither source is readable.

    /proc/uptime on Linux; on macOS/BSD there is no /proc, so derive it from
    the boot timestamp (`sysctl -n kern.boottime` prints
    ``{ sec = 1784096081, usec = … } <date>``).
    """
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["sysctl", "-n", "kern.boottime"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        m = re.search(r"sec\s*=\s*(\d+)", out.stdout)
        if m:
            return max(0.0, time.time() - int(m.group(1)))
    except Exception:
        pass
    return None


def _read_uptime_human() -> str | None:
    """Format host uptime as '12d' / '5h' / '42m'."""
    seconds = _read_uptime_seconds()
    if seconds is None:
        return None
    days = int(seconds // 86400)
    if days >= 1:
        return tr("commands.uptime_days", n=days)
    hours = int(seconds // 3600)
    if hours >= 1:
        return tr("commands.uptime_hours", n=hours)
    mins = int(seconds // 60)
    return tr("commands.uptime_mins", n=mins)


async def _build_status_text() -> str:
    """Compose the full /status message body. Pure string output, no send.

    The heavy lifting happens in _build_status_text_sync inside
    asyncio.to_thread: the body runs several subprocess calls (and plugin
    sections may probe mounts/filesystems) — doing that on the event loop
    froze every topic for seconds, and a hung filesystem froze the whole
    bot.
    """
    try:
        windows = await tmux_manager.list_windows()
    except Exception:
        windows = []
    running_ids = await tmux_manager.agent_running_ids(windows)
    return await asyncio.to_thread(_build_status_text_sync, windows, running_ids)


def _container_tmux_sessions(container: str) -> set[str]:
    """tmux session names inside a container (empty set on any failure).

    Sync sibling of ``docker_driver.list_sessions`` for the /status builder,
    which already runs blocking `docker` calls in its worker thread.
    """
    try:
        result = subprocess.run(
            [
                "docker",
                "exec",
                container,
                "tmux",
                "list-sessions",
                "-F",
                "#{session_name}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return set()
    if result.returncode != 0:
        return set()
    return {line for line in result.stdout.split() if line}


def _build_status_text_sync(windows: list, running_ids: set[str]) -> str:
    """Blocking body of /status — must be called via asyncio.to_thread."""
    warnings: list[str] = []
    sections: list[str] = []

    # --- Docker container snapshot (consumed by Agents + Docker sections) -
    # Isolated docker-agents (config.active_docker_agents()) are
    # rendered in the Agents section, not in Docker — they're agents
    # conceptually, just sandboxed. Pull `docker ps` once and feed both
    # sections from the same map so we don't hit the docker socket twice.
    docker_status: dict[str, str] = {}
    try:
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Status}}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            for line in result.stdout.strip().splitlines():
                if not line:
                    continue
                name, _, st = line.partition("\t")
                docker_status[name] = st or "?"
    except Exception:
        pass
    docker_agent_containers: set[str] = {
        a.container for a in config.active_docker_agents()
    }

    def _docker_is_up(st: str) -> bool:
        return "Up" in st or "healthy" in st

    # --- Agents -----------------------------------------------------------
    alive_agents: list[str] = []
    dead_agents: list[str] = []
    for w in windows:
        if w.window_name == "__main__":
            continue
        if w.window_id in running_ids:
            alive_agents.append(w.window_name)
        else:
            dead_agents.append(w.window_name)

    # Isolated docker-agents — Up/healthy → alive, otherwise (missing from
    # `docker ps` or status not "Up") → dead with a warning. Container
    # name and agent name may differ (DockerAgentConfig.container defaults
    # to .name but can be overridden), so we lookup by container.
    alive_docker_agents: list[str] = []
    dead_docker_agents: list[tuple[str, str]] = []
    for agent in config.active_docker_agents():
        st = docker_status.get(agent.container)
        if st and _docker_is_up(st):
            alive_docker_agents.append(agent.name)
        else:
            dead_docker_agents.append(
                (agent.name, st or tr("commands.status_not_started"))
            )
            warnings.append(tr("commands.status_warn_agent", name=agent.name))

    # Sibling agents living inside those containers (docker:<agent>/<slug>):
    # they exist as bound topics, not config entries, so the loop above can't
    # see them. Alive = their own tmux session is up in the container — one
    # `tmux ls` per container, not per agent. No warning when one is down:
    # unlike a configured agent, a stopped sibling is usually the user's own
    # «⏹ End session».
    sessions_by_container: dict[str, set[str]] = {}
    for binding in sorted(
        {
            value
            for _, _, value in session_manager.iter_thread_bindings()
            if session_manager.is_docker_sub_agent(value)
        }
    ):
        target = session_manager.resolve_docker_target(binding)
        if target is None:
            continue
        container = target.agent.container
        if container not in sessions_by_container:
            sessions_by_container[container] = _container_tmux_sessions(container)
        name = session_manager.get_display_name(binding)
        if target.tmux_session in sessions_by_container[container]:
            alive_docker_agents.append(name)
        else:
            dead_docker_agents.append((name, tr("commands.status_stopped")))

    # Sort alive and dead independently: alive α-sorted, then dead α-sorted.
    # Both groups mix tmux and docker entries; the
    # ` · 🐳` suffix tells them apart visually.
    alive_combined: list[tuple[str, bool]] = sorted(
        [(n, False) for n in alive_agents] + [(n, True) for n in alive_docker_agents],
        key=lambda p: p[0],
    )
    dead_combined: list[tuple[str, bool, str]] = sorted(
        [(n, False, tr("commands.status_stopped")) for n in dead_agents]
        + [(n, True, st) for (n, st) in dead_docker_agents],
        key=lambda p: p[0],
    )
    total_agents = len(alive_combined) + len(dead_combined)
    if total_agents > 0:
        alive_items = [
            f"{n} · 🐳" if is_docker else n for (n, is_docker) in alive_combined
        ]
        dead_items = [
            f"🔴 {n} · 🐳 — {st}" if is_docker else f"🔴 {n} ({st})"
            for (n, is_docker, st) in dead_combined
        ]
        agent_lines = [
            tr(
                "commands.status_agents",
                alive=len(alive_combined),
                total=total_agents,
            )
        ]
        agent_lines.extend(_tree_list(alive_items + dead_items))
        sections.append("\n".join(agent_lines))

    # --- Docker -----------------------------------------------------------
    # Plain containers only — isolated agents are rendered above.
    docker_ok: list[str] = []
    docker_bad: list[tuple[str, str]] = []
    for name, st in docker_status.items():
        if name in docker_agent_containers:
            continue
        if _docker_is_up(st):
            docker_ok.append(name)
        else:
            docker_bad.append((name, st))
            warnings.append(f"docker {name}")
    total = len(docker_ok) + len(docker_bad)
    if total > 0:
        items = sorted(docker_ok) + [
            f"🔴 {n} — {st}" for (n, st) in sorted(docker_bad, key=lambda p: p[0])
        ]
        lines_d = [f"🐳 Docker · {len(docker_ok)}/{total}"]
        lines_d.extend(_tree_list(items))
        sections.append("\n".join(lines_d))

    # --- Systemd user services (whitelist) -------------------------------
    try:
        result = subprocess.run(
            [
                "systemctl",
                "--user",
                "list-units",
                "--type=service",
                "--state=running",
                "--no-legend",
                "--plain",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        services: list[str] = []
        if result.returncode == 0:
            for line in result.stdout.strip().splitlines():
                line = line.strip()
                if not line:
                    continue
                name = line.split()[0]
                if name.endswith(".service"):
                    name = name[: -len(".service")]
                if name in STATUS_USER_SERVICES_WHITELIST:
                    services.append(name)
        if services:
            svc_lines = [tr("commands.status_background", n=len(services))]
            svc_lines.extend(_tree_list(services))
            sections.append("\n".join(svc_lines))
    except Exception:
        pass

    # --- Resources (disk + RAM with bars) --------------------------------
    # Label widths chosen to keep the bar column aligned across both rows
    # ("Disk" is 4 chars, "RAM" is 3) — padding to 5 in
    # Python str width gets us close enough in Telegram's body font.
    res_lines = [tr("commands.status_resources")]
    try:
        # $HOME's filesystem, NOT "/": on macOS "/" is the sealed read-only
        # system volume, so `df /` reports a flat ~1% however full the Mac
        # actually is — a green bar on a disk with no space left. $HOME lands
        # on the Data volume, and on a Linux server it is normally "/" anyway,
        # so the number there is unchanged. statvfs also drops the `df`
        # subprocess and its column-index parsing.
        usage = shutil.disk_usage(Path.home())
        pct = usage.used / usage.total * 100 if usage.total else 0
        emoji = _threshold_emoji(pct)
        if pct >= 80:
            warnings.append(tr("commands.status_warn_disk", pct=int(pct)))
        res_lines.append(
            f" {emoji} {tr('commands.status_disk'):<6}`{_progress_bar(pct)}`  {int(pct):>3}%   "
            f"{_human_bytes(usage.used)} / {_human_bytes(usage.total)}"
        )
    except Exception:
        pass
    try:
        mem = _read_memory_bytes()
        if mem is None:
            raise ValueError("no memory source")
        used_b, total_b = mem
        pct = used_b / total_b * 100 if total_b else 0
        emoji = _threshold_emoji(pct)
        if pct >= 80:
            warnings.append(tr("commands.status_warn_ram", pct=int(pct)))
        used_gb = used_b / (1024**3)
        total_gb = total_b / (1024**3)
        res_lines.append(
            f" {emoji} {'RAM':<6}`{_progress_bar(pct)}`  {int(pct):>3}%   "
            f"{used_gb:.1f}G / {total_gb:.1f}G"
        )
    except Exception:
        pass
    if len(res_lines) > 1:
        sections.append("\n".join(res_lines))

    # --- Mounts -----------------------------------------------------------
    # Vertical list under the header, same shape as agents/docker — user
    # prefers a consistent visual rhythm across sections.

    # --- Plugin sections (mounts, preview fleets, …) ----------------------
    # Host-specific integrations contribute their own blocks + warnings here
    # (see plugins.status_sections). We're already on the worker thread.
    plugin_sections, plugin_warnings = plugins.status_sections()
    sections.extend(plugin_sections)
    warnings.extend(plugin_warnings)

    # --- Cron schedule (expandable blockquote for detail) ----------------
    try:
        crontab = subprocess.run(
            ["crontab", "-l"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        entries: list[tuple[str, str, str | None]] = []
        if crontab.returncode == 0:
            entries = _cron_parse_crontab(crontab.stdout)
        if entries:
            cron_active = _cron_daemon_active()
            # None = couldn't tell (no systemd — e.g. macOS, where cron is a
            # launchd job started on demand). Treat unknown as fine: a red
            # header and a "cron stopped" warning on a host whose cron is
            # running perfectly is a false alarm, and a false alarm every
            # /status is worse than a missed one.
            header_emoji = "🔴" if cron_active is False else "🟢"
            if cron_active is False:
                warnings.append(tr("commands.cron_stopped"))
            grouped = _format_cron_groups(entries)
            grouped_text = "\n".join(grouped)
            # Telegram caps a single message at 4096 chars. MarkdownV2
            # conversion can inflate the body 1.2-1.5× via escapes, so we
            # gate on a conservative 2500-char ceiling for just this block.
            # When it triggers, drop the per-task list and keep just the
            # group counts — much terser, still informative.
            if len(grouped_text) > 2500:
                group_counts: dict[str, int] = {}
                for line in grouped:
                    if line.startswith(" ⏰") or line.startswith(" 🚀"):
                        group_counts[line.strip()] = 0
                    elif line.lstrip().startswith(("├", "└")):
                        last = list(group_counts.keys())[-1] if group_counts else None
                        if last:
                            group_counts[last] += 1
                grouped_text = "\n".join(
                    tr("commands.status_n_tasks", name=name, n=n)
                    for name, n in group_counts.items()
                )
            cron_block = (
                tr("commands.status_schedule", emoji=header_emoji, n=len(entries))
                + TranscriptParser.EXPANDABLE_QUOTE_START
                + grouped_text
                + TranscriptParser.EXPANDABLE_QUOTE_END
            )
            sections.append(cron_block)
    except Exception:
        pass

    # --- Header (summary) -------------------------------------------------
    if warnings:
        summary = tr("commands.status_warnings", n=len(warnings))
    else:
        summary = tr("commands.status_all_ok")
    uptime = _read_uptime_human()
    header = tr("commands.status_header", summary=summary)
    if uptime:
        header += f"\n🕐 uptime {uptime}"
    return header + "\n\n" + "\n\n".join(sections)


def _status_keyboard() -> InlineKeyboardMarkup:
    # Host-specific integrations (e.g. the drive plugin's «Fix Drive») add
    # their buttons via plugins.status_buttons(); the core row is Refresh only.
    row = [
        InlineKeyboardButton(
            tr("commands.status_refresh"), callback_data=CB_STATUS_REFRESH
        )
    ]
    row.extend(plugins.status_buttons())
    return InlineKeyboardMarkup([row])


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show server status: agents, Docker, services, resources, cron
    schedule + plugin sections. Includes the refresh inline keyboard."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    text = await _build_status_text()
    await safe_reply(update.message, text, reply_markup=_status_keyboard())


Tab = Literal["nav", "act", "ses"]


def _action_home_tab(action: str) -> Tab:
    """The tab a panel action's button lives on.

    Post-action repaints and confirm-cancel return here, so the user lands
    back on the buttons they tapped from. Lifecycle + configuration actions
    live on «Session»; everyday actions on «Actions».
    """
    return "ses" if action in ("kill", "restart", "fresh") else "act"


# Confirmation copy for destructive / restart panel actions.
# (description, short_button_label) — the description is shown in the panel
# caption above the button by callbacks._show_confirm; the label goes on the
# button. Kept here so the keyboard builder and the confirm handler share one
# source of truth. Descriptions are plain text (no Markdown) — _show_confirm
# escapes them for MarkdownV2 before sending.
#
# A `.get(key, default)`-compatible object (not a plain dict) so the copy is
# resolved through `tr` at access time (a catalog edit takes effect without a
# reload), while callbacks.py keeps consuming it as
# `CONFIRM_COPY.get(action, ("", ""))`.
class _ConfirmCopy:
    def get(self, key: str, default: tuple[str, str] = ("", "")) -> tuple[str, str]:
        table: dict[str, tuple[str, str]] = {
            "clear": (
                tr("commands.confirm_clear_desc"),
                tr("commands.confirm_clear_btn"),
            ),
            "compact": (
                tr("commands.confirm_compact_desc"),
                tr("commands.confirm_compact_btn"),
            ),
            "kill": (
                tr("commands.confirm_kill_desc"),
                tr("commands.confirm_kill_btn"),
            ),
            # restart/fresh aren't destructive (both keep the old session's
            # JSONL), but the labels alone don't say what they do — the
            # description is where that's explained.
            "restart": (
                tr("commands.confirm_restart_desc"),
                tr("commands.confirm_restart_btn"),
            ),
            "fresh": (
                tr("commands.confirm_fresh_desc"),
                tr("commands.confirm_fresh_btn"),
            ),
        }
        return table.get(key, default)


CONFIRM_COPY = _ConfirmCopy()

# Confirm-button colour grammar (from the design panel):
#   red   = «yes, destroy it» — irreversible loss (clear / kill / delete agent)
#   green = «yes, on to a fresh state» — restart / new session (recoverable)
#   blue  = «yes, go on» — a reversible op (compact); the default
# Cancel always stays neutral so the coloured commit button draws the eye.
_DESTRUCTIVE_CONFIRMS = {"clear", "kill"}
_FORWARD_CONFIRMS = {"restart", "fresh"}


def _build_commands_keyboard(
    window_id: str,
    *,
    tab: Tab = "nav",
    confirming: str | None = None,
) -> InlineKeyboardMarkup:
    """Agent panel keyboard with three tabs (Keys / Actions / Session).

    Nav tab («Keys») — raw key presses for driving Claude's TUI:
    arrows, Esc, ^C, ^B, Enter, "/", plus «Wipe input» (an input-line
    op, so it lives with the keys). Key presses route through the
    screenshot-keys handler (CB_KEYS_PREFIX:kb), which knows how to send
    a key and refresh the photo while preserving the active tab.

    Act tab («Actions») — the everyday on-the-fly toggles: Mode / Effort /
    Compact / Clear. Kept to two rows so the pane photo — the actual
    content — stays on screen instead of being pushed off by the keyboard.

    Ses tab («Session») — session config & diagnostics (Model / Context /
    MCP) and lifecycle (Resume / New / Restart / End / worktree
    fork+delete).

    Colour grammar (see architecture.md): the grid is neutral except two
    accents — blue on the primary tap (Refresh) and red only on 🗑
    delete-agent (worktree topics). Clear and End are neutral in the grid
    by user preference: the loss warning lives on their red confirm step.
    Green appears only on confirm buttons, never in the grid.

    Confirmation layout — shown when ``confirming`` is set; it suspends
    the tab UI entirely and offers a single yes/cancel pair. Destructive
    actions flip here first; confirm/cancel returns to the action's home
    tab (``_action_home_tab``).
    """
    # Truncated to the shared budget (callback_data caps at 64 bytes); the
    # stale-panel guard truncates the same way, so a long binding still matches.
    wid_short = window_id[:CALLBACK_WID_MAX]

    if confirming:
        # The full explanation of what each action does lives in the panel
        # caption above the button (set by callbacks._show_confirm from
        # CONFIRM_COPY), not in the button label — Telegram clips long
        # labels, so a description-in-button got truncated. The button is
        # just a short «Yes, …» confirmation.
        yes_label = CONFIRM_COPY.get(
            confirming, ("", tr("commands.confirm_default_btn"))
        )[1]
        if confirming in _DESTRUCTIVE_CONFIRMS:
            yes_style = KeyboardButtonStyle.DANGER
        elif confirming in _FORWARD_CONFIRMS:
            yes_style = KeyboardButtonStyle.SUCCESS
        else:
            yes_style = KeyboardButtonStyle.PRIMARY
        # Cancel returns to the tab the action was tapped from.
        home_tab = _action_home_tab(confirming)
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        yes_label,
                        callback_data=f"cm:cfm:{confirming}:{wid_short}"[:64],
                        style=yes_style,
                    )
                ],
                [
                    InlineKeyboardButton(
                        tr("commands.cancel"),
                        callback_data=f"{CB_CMD_CANCEL}{home_tab}:{wid_short}"[:64],
                    )
                ],
            ]
        )

    def cmd_btn(
        label: str, prefix: str, *, style: KeyboardButtonStyle | None = None
    ) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            label, callback_data=f"{prefix}{wid_short}"[:64], style=style
        )

    def key_btn(label: str, key_id: str) -> InlineKeyboardButton:
        # Reuses the screenshot-keys callback so the nav tab and any
        # legacy screenshot messages still in chat speak the same wire
        # format. _handle_screenshot_keys parses kb:<key_id>:<window>.
        return InlineKeyboardButton(
            label, callback_data=f"{CB_KEYS_PREFIX}{key_id}:{wid_short}"[:64]
        )

    # Tab switcher row — the active tab swaps its icon for a «▸» pointer.
    # A suffix marker (`label ·`) made the longest label («⚙️ Session ·»)
    # overflow the three-per-row button width on phones and Telegram clipped
    # it to «Sessio…»; replacing the wide emoji with a narrow pointer keeps
    # the active label strictly narrower than the idle one. Tapping the
    # active tab is a no-op (same callback re-renders the same keyboard);
    # we still emit the callback so Telegram closes the spinner instead of
    # leaving it spinning.
    def tab_btn(tab_id: Tab, label_key: str) -> InlineKeyboardButton:
        label = tr(label_key)
        if tab == tab_id:
            parts = label.split(" ", 1)
            label = f"▸ {parts[1]}" if len(parts) == 2 else f"▸ {label}"
        return InlineKeyboardButton(
            label, callback_data=f"{CB_CMD_TAB}{tab_id}:{wid_short}"[:64]
        )

    tab_row = [
        tab_btn("nav", "commands.tab_nav"),
        tab_btn("act", "commands.tab_act"),
        tab_btn("ses", "commands.tab_ses"),
    ]

    # Refresh button repeats the active tab so the rendered photo comes back
    # with the same keyboard layout the user was looking at. Full-width on both
    # tabs — «Wipe input» now lives in the act-tab body grid.
    refresh_row = [
        InlineKeyboardButton(
            tr("commands.refresh"),
            callback_data=f"{CB_CMD_REFRESH}{tab}:{wid_short}"[:64],
            style=KeyboardButtonStyle.PRIMARY,
        )
    ]

    # Gate divergent buttons on the bound agent's runtime capabilities — the
    # panel reflects what the AGENT can do, not Claude Code's command set (see
    # runtimes.AgentRuntime.panel_actions). No `if codex:` here: a button whose
    # action id isn't in the runtime's set is simply omitted. Universal keys
    # (arrows/slash/enter/wipe) and lifecycle (resume/new/restart/end) aren't
    # gated — every agent CLI runs in a pane and can be restarted.
    def supports(action: str) -> bool:
        return session_manager.agent_supports(window_id, action)

    if tab == "nav":
        # Top row, the Ctrl combos: ⎋ ^C — «oops, cancel/interrupt»; ^B —
        # push a running subagent / long bash command into the background and
        # keep talking (only for runtimes with background tasks). Bottom, the
        # working row / ← → ↑ ↓ ⏎ — open the agent's slash menu, walk it
        # (←/→ move across dialog tabs, e.g. in permission prompts) and
        # confirm. Arrows in reading order: left, right, up, down. Split in
        # two because the groups have opposite moods, and mixing them into one
        # row makes the eye hunt for the right key every time. «Wipe input»
        # belongs here too — it also operates on the input line.
        # (A design review suggested separating ⏎ from ↓; the user reverted it
        # — one navigation row is handier, and misses don't happen in practice.)
        ctrl_row = [key_btn("⎋ Esc", "esc"), key_btn("Ctrl + C", "cc")]
        if supports("background"):
            ctrl_row.append(key_btn("Ctrl + B", "cb"))
        body = [
            ctrl_row,
            [
                key_btn("/", "slash"),
                key_btn("←", "lt"),
                key_btn("→", "rt"),
                key_btn("↑", "up"),
                key_btn("↓", "dn"),
                key_btn("⏎", "ent"),
            ],
            [cmd_btn(tr("commands.btn_wipe_input"), CB_CMD_WIPE_INPUT)],
        ]
    elif tab == "act":
        # Everyday actions only. Mode and Effort are on-the-fly toggles (a
        # pair in spirit); Compact/Clear operate on the context. Buttons the
        # runtime doesn't have (codex folds Mode/Effort into /model) drop out
        # and the rest pack two per row — the panel photo stays on screen.
        act_btns: list[InlineKeyboardButton] = []
        if supports("mode"):
            act_btns.append(cmd_btn(tr("commands.btn_mode"), CB_CMD_MODE_CYCLE))
        if supports("effort"):
            act_btns.append(cmd_btn(tr("commands.btn_effort"), CB_CMD_EFFORT))
        if supports("compact"):
            act_btns.append(cmd_btn(tr("commands.btn_compact"), CB_CMD_COMPACT))
        if supports("clear"):
            # Neutral in the grid (user's call — the everyday tab shouldn't
            # carry a red button); the loss warning lives in the red confirm.
            act_btns.append(cmd_btn(tr("commands.btn_clear"), CB_CMD_CLEAR))
        body = [act_btns[i : i + 2] for i in range(0, len(act_btns), 2)]
    else:
        # «Session»: config/diagnostics + lifecycle. Model/Context/MCP have
        # short labels and fit one row; buttons the runtime lacks (codex has
        # no /context) drop out. The lifecycle row is universal.
        config_row: list[InlineKeyboardButton] = []
        if supports("model"):
            config_row.append(cmd_btn(tr("commands.btn_model"), CB_CMD_MODEL))
        if supports("context"):
            config_row.append(cmd_btn(tr("commands.btn_context"), CB_CMD_CONTEXT))
        if supports("mcp"):
            config_row.append(cmd_btn("🔌 MCP", CB_CMD_MCP))
        body = []
        if config_row:
            body.append(config_row)
        body.append(
            [
                cmd_btn(tr("commands.btn_resume"), CB_CMD_RESUME),
                cmd_btn(tr("commands.btn_new"), CB_CMD_FRESH),
            ]
        )
        body.append(
            [
                cmd_btn(tr("commands.btn_restart"), CB_CMD_RESTART),
                # Neutral like Clear (user's call) — the red confirm step
                # carries the warning.
                cmd_btn(tr("commands.btn_end"), CB_CMD_KILL),
            ]
        )
        # Parallel-agent buttons, ONE PER ROW. 🌳 forks a worktree agent (own
        # branch+dir) — shown when the topic can fork a repo (worktree topic,
        # or cwd is a git repo), whatever CLI runs in it. ➕
        # starts a sibling on the SAME files (same container / same directory)
        # — no repo needed, so it also shows for docker agents and plain
        # folders. Both hide rather than error on tap
        # (session_manager.can_offer_*). Full width because their labels are
        # the longest in the panel: paired, Telegram clipped «➕ One more
        # agent» to «➕ One more ag…» on a phone (operator report 2026-09-04).
        if session_manager.can_offer_worktree(window_id):
            body.append([cmd_btn(tr("commands.btn_new_worktree"), CB_WT_NEW)])
        if session_manager.can_offer_sibling(window_id):
            body.append([cmd_btn(tr("commands.btn_new_sibling"), CB_SIB_NEW)])
        # Explicit instant delete of agent + topic (no waiting for the
        # hard-delete probe). Own row: the pair above already fills the width,
        # and a red button crammed as a third label clips. Shown ONLY for
        # agents created as extras beside another one — a 🌳 worktree agent
        # (own callback: it weighs unmerged git work first) or a ➕ sibling
        # (session_manager.can_delete_agent). A main topic holds the project's
        # whole history, so it deliberately has no delete button at all —
        # there is nothing to mis-tap.
        if session_manager.is_worktree_window(window_id):
            delete_cb = CB_WT_DEL
        elif session_manager.can_delete_agent(window_id):
            delete_cb = CB_AGENT_DEL
        else:
            delete_cb = None
        if delete_cb:
            body.append(
                [
                    cmd_btn(
                        tr("commands.btn_delete_agent"),
                        delete_cb,
                        style=KeyboardButtonStyle.DANGER,
                    )
                ]
            )

    return InlineKeyboardMarkup([tab_row, *body, refresh_row])


async def commands_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Open the agent-control inline menu with a live terminal screenshot.

    Sends a photo of the current tmux pane plus an inline keyboard of
    Claude Code slash commands and kikubot actions. Each button runs
    against the topic's bound agent; the photo refreshes after every
    action so the user sees what the command did.
    """
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    thread_id = get_thread_id(update)
    wid = session_manager.resolve_window_for_thread(user.id, thread_id)
    if not wid:
        await safe_reply(update.message, tr("commands.no_session_in_topic"))
        return

    display = session_manager.get_display_name(wid)
    pane_text = await session_manager.capture_pane(wid, with_ansi=True)
    if not pane_text:
        # A container agent with no pane is the recoverable case (a docker
        # restart wipes every sibling's tmux session), and the 🔄 button that
        # fixes it lives inside the very panel this capture just failed to
        # build — so offer the way back here instead of a dead end.
        from .agent_restart import offer_docker_revive

        chat_id = session_manager.resolve_chat_id(user.id, thread_id)
        if session_manager._is_docker_binding(wid) and await offer_docker_revive(
            context.bot, chat_id, thread_id, wid
        ):
            return
        await safe_reply(update.message, tr("commands.agent_unavailable", name=display))
        return

    safe_name = escape_markdown(display, version=2)
    caption = tr("commands.agent_caption", name=safe_name)
    keyboard = _build_commands_keyboard(wid, tab="nav")

    # If this exact pane was uploaded before in this bot's lifetime (agent idle
    # since the last screenshot), reuse Telegram's file_id — no render, no
    # upload. On a stale-file_id BadRequest, drop it and render fresh. Same
    # pane_cache the 🔄-refresh path uses, so the next refresh hash-skips too.
    pane_h = pane_cache.pane_hash(pane_text)
    cached_file_id = pane_cache.get_file_id(pane_h)
    sent = None
    if cached_file_id is not None:
        try:
            sent = await update.message.reply_photo(
                photo=cached_file_id,
                caption=caption,
                parse_mode=PARSE_MODE,
                reply_markup=keyboard,
            )
        except BadRequest:
            pane_cache.forget_file_id(pane_h)
            sent = None
    if sent is None:
        png_bytes = await text_to_image(pane_text, with_ansi=True)
        sent = await update.message.reply_photo(
            photo=io.BytesIO(png_bytes),
            caption=caption,
            parse_mode=PARSE_MODE,
            reply_markup=keyboard,
        )
        if sent.photo:
            pane_cache.set_file_id(pane_h, sent.photo[-1].file_id)
    if sent:
        pane_cache.set_hash(sent.message_id, pane_h)
        if thread_id is not None:
            pane_cache.note_panel(user.id, thread_id, sent.message_id)


async def _revive_and_report(msg: Message, user_id: int, thread_id: int) -> bool:
    """Rebuild this topic's agent (same folder/CLI/session) and say so.

    Returns False when the topic has nothing to rebuild from, so the caller can
    fall back to its own «no session here» reply.
    """
    from .agent_restart import ReviveError, revive_topic_agent

    try:
        _, display = await revive_topic_agent(user_id, thread_id)
    except ReviveError as e:
        if e.key == "restart.nothing_to_revive":
            return False
        await safe_reply(msg, tr(e.key, **e.fmt))
        return True
    await safe_reply(msg, tr("restart.revived", name=display))
    return True


async def restart_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Restart a Claude agent. Topic binding first, then optional /restart <name>.

    Tmux path: send /exit then re-invoke claude in the same window.
    Docker path: kill the container's tmux session and recreate it with
    Claude running in /workspace.
    """
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    thread_id = get_thread_id(update)
    text = update.message.text or ""
    # Only treat as "/restart <name>" if the message actually starts with a
    # slash command. ReplyKeyboard taps arrive as plain labels like
    # "🔄 Restart" — those must fall through to topic-binding resolution.
    parts_cmd = text.strip().split(maxsplit=1) if text.startswith("/") else []

    # Resolution: either the arg (tmux agent by name / docker agent by name)
    # or the topic binding. ``target_wid`` is the binding value (``@<id>`` or
    # ``docker:<name>``); the branches below route accordingly.
    target_wid: str | None = None
    agent_name: str = ""

    if len(parts_cmd) >= 2:
        requested = parts_cmd[1].strip()
        agent_name = requested
        docker_agent = config.get_docker_agent(requested)
        if docker_agent and config.docker_agents_enabled:
            # Canonical name: a user-cased "docker:Assistant" would miss
            # the window_state (no session resume) and the display map.
            target_wid = f"docker:{docker_agent.name}"
            agent_name = docker_agent.name
        else:
            windows = await tmux_manager.list_windows()
            # Accept both literal match and the project-agent "-dev"
            # convention: mail/whoami.sh derives "<project>-dev" but the
            # tmux window is "<project>" (the dir name). Without strip,
            # `/restart kikubot-dev` would fail to find the "kikubot" window.
            target_name = requested.lower()
            stripped = target_name.removesuffix("-dev")
            for w in windows:
                wn = w.window_name.lower()
                if wn == target_name or wn == stripped:
                    target_wid = w.window_id
                    agent_name = w.window_name
                    break
    elif thread_id is not None:
        target_wid = session_manager.resolve_window_for_thread(user.id, thread_id)
        if target_wid:
            agent_name = session_manager.get_display_name(target_wid)

    if not target_wid:
        if agent_name:
            await safe_reply(
                update.message, tr("commands.agent_not_found", name=agent_name)
            )
            return
        # No binding: the window died and was reaped, taking the binding with
        # it. /restart still means "bring this agent back" — rebuild it from
        # what the topic remembers (folder + CLI + newest session).
        if thread_id is not None and await _revive_and_report(
            update.message, user.id, thread_id
        ):
            return
        await safe_reply(update.message, tr("commands.no_session_in_topic"))
        return

    ws = session_manager.get_window_state(target_wid)
    session_id = ws.session_id if ws else ""

    # /exit and its Enter are typed into a tmux pane (a busy agent takes them
    # as a prompt, a dialog as its highlighted answer); a docker restart kills
    # the session outright, with whatever runs in the background.
    from .agent_restart import restart_precheck
    from .agent_restart import restart_refused as refused_text

    blocked = await restart_precheck(target_wid)
    if blocked is not None:
        text, keyboard = refused_text(target_wid, blocked, fresh=False)
        await safe_reply(update.message, text, reply_markup=keyboard)
        return

    await safe_reply(update.message, tr("commands.restarting", name=agent_name))

    if session_manager._is_docker_binding(target_wid):
        target = session_manager.resolve_docker_target(target_wid)
        if not target or not await docker_driver.is_container_alive(
            target.agent.container
        ):
            await safe_reply(update.message, tr("commands.container_not_running"))
            return
        from .agent_restart import restart_docker_agent
        from .callbacks import _wait_pane_ready

        started = await restart_docker_agent(
            target_wid, session_id or None, _wait_pane_ready
        )
        if not started:
            await safe_reply(
                update.message,
                tr("commands.restart_no_tmux", name=agent_name),
            )
            return
        if await docker_driver.has_session(
            target.agent.container, session=target.tmux_session
        ):
            await safe_reply(update.message, tr("commands.restarted", name=agent_name))
        else:
            await safe_reply(
                update.message,
                tr("commands.restart_maybe_failed", name=agent_name),
            )
        return

    # Tmux path — original behavior.
    target_window = await tmux_manager.find_window_by_id(target_wid)
    if not target_window:
        if thread_id is not None and await _revive_and_report(
            update.message, user.id, thread_id
        ):
            return
        await safe_reply(update.message, tr("commands.window_gone", name=agent_name))
        return

    from .agent_restart import restart_refused
    from .callbacks import _relaunch_tmux_agent

    result = await _relaunch_tmux_agent(
        target_window.window_id, target_window.window_name, session_id or None
    )
    if not result.exited:
        text, keyboard = restart_refused(target_wid, result, fresh=False)
        await safe_reply(update.message, text, reply_markup=keyboard)
        return

    # The relaunch already waited for the new CLI's input box.
    w = await tmux_manager.find_window_by_id(target_window.window_id)
    if w and await tmux_manager.is_agent_running(w):
        await safe_reply(update.message, tr("commands.restarted", name=agent_name))
    else:
        await safe_reply(
            update.message,
            tr("commands.restart_maybe_failed", name=agent_name),
        )


async def topic_closed_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle topic closure — kill the associated tmux window and clean up state."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return

    thread_id = get_thread_id(update)
    if thread_id is None:
        return

    # Worktree topics run the git safety guard (⚪ auto-teardown vs 🟢/🟡 keep
    # the agent alive + offer a choice) instead of the unconditional teardown.
    meta = session_manager.get_worktree_meta(user.id, thread_id)
    if meta is not None:
        from .worktrees import handle_worktree_topic_close

        chat_id = session_manager.resolve_chat_id(user.id, thread_id)
        await handle_worktree_topic_close(
            context.bot, user.id, thread_id, meta, chat_id
        )
        return

    wid = session_manager.get_window_for_thread(user.id, thread_id)
    if wid:
        display = session_manager.get_display_name(wid)
        # A sibling agent inside a container has no host tmux window; its
        # in-container session has to be killed explicitly or it survives its
        # topic forever (nothing else can reach it).
        from .siblings import teardown_sibling

        await teardown_sibling(user.id, thread_id, wid)
        w = await tmux_manager.find_window_by_id(wid)
        if w:
            await tmux_manager.kill_window(w.window_id)
            logger.info(
                "Topic closed: killed window %s (user=%d, thread=%d)",
                display,
                user.id,
                thread_id,
            )
        else:
            logger.info(
                "Topic closed: window %s already gone (user=%d, thread=%d)",
                display,
                user.id,
                thread_id,
            )
        session_manager.unbind_thread(user.id, thread_id)
        session_manager.forget_thread_runtime(user.id, thread_id)
        await clear_topic_state(user.id, thread_id, context.bot, context.user_data)
    else:
        logger.debug(
            "Topic closed: no binding (user=%d, thread=%d)", user.id, thread_id
        )


# Parent directories (under $HOME) scanned by topic-name → tmux directory
# auto-bind. From KIKUBOT_TOPIC_DIR_ROOTS; defaults to this server's
# ``projects,agents``. Order matters: the first root wins if the same name
# exists in several (project repos are the common case).
_TOPIC_DIR_PARENTS: tuple[str, ...] = config.topic_dir_roots


def _find_matching_dir_for_topic(name: str) -> Path | None:
    """Match a topic name to ``~/projects/<name>`` or ``~/agents/<name>``.

    Skips dotfiles and underscore-prefixed names (the latter are server
    infra dirs like ``_docker``, ``_tools``, ``_plans``). Returns ``None``
    when nothing matches; caller falls back to the normal directory
    browser flow.
    """
    if not name or name.startswith(".") or name.startswith("_"):
        return None
    if "/" in name or "\\" in name or ".." in name:
        return None
    home = Path.home()
    lname = name.lower()
    for parent in _TOPIC_DIR_PARENTS:
        parent_dir = home / parent
        if not parent_dir.is_dir():
            continue
        # One scan, exact match preferred over a case-folded one. Testing
        # (parent_dir / name).is_dir() as a fast path instead looks harmless
        # and is not: on a case-INSENSITIVE filesystem (APFS and HFS+ by
        # default, i.e. most Macs) it answers True for "KIKUBOT" when the
        # folder on disk is "kikubot", and hands back the caller's spelling.
        # That path then becomes the pane's cwd, and Claude Code derives its
        # project directory from the cwd STRING — so the same folder gets two
        # different transcript homes depending on how the topic was spelled,
        # and the session lookup misses. Always bind to the name as it is
        # actually spelled on disk.
        case_fold_match: Path | None = None
        try:
            entries = sorted(parent_dir.iterdir())
        except OSError:
            # Unreadable root (odd permissions, a stale network mount): skip
            # it rather than propagate — the caller falls back to the browser.
            continue
        for entry in entries:
            ename = entry.name
            # Skip dotfiles and infra dirs (_docker, _tools, _plans).
            if ename.startswith(".") or ename.startswith("_"):
                continue
            if not entry.is_dir():
                continue
            if ename == name:
                return entry
            if case_fold_match is None and ename.lower() == lname:
                case_fold_match = entry
        if case_fold_match is not None:
            return case_fold_match
    return None


async def _try_auto_bind_topic(
    user_id: int,
    thread_id: int,
    name: str,
    msg: object,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    """Try to auto-bind ``thread_id`` based on its display name.

    Two flavours of match (checked in order):

    1. **Docker agent** (``DOCKER_AGENTS`` env) — bind to ``docker:<name>``
       immediately, no tmux window involved (the container *is* the workdir).
    2. **Tmux directory** — if ``~/projects/<name>`` or ``~/agents/<name>``
       exists: create a tmux window in that path and bind. When existing
       Claude sessions are present in the dir, surface the session picker
       so the user can resume or start fresh; otherwise create new silently.

    Returns ``True`` when something was attempted (docker bind, tmux window
    created, or session picker shown) so callers can decide whether to fall
    back to other flows. ``msg`` is used only as a target for ``safe_reply``
    confirmations — pass the ``forum_topic_created`` service message.
    """
    assert isinstance(msg, Message)

    # Idempotency: if the thread is already bound (e.g. the bot created the
    # topic itself and bound it explicitly), the self-emitted
    # forum_topic_created must not re-bind or spawn a second window.
    if session_manager.get_window_for_thread(user_id, thread_id):
        return True

    # --- 1. Docker agent match ---
    if config.docker_agents_enabled:
        agent = config.get_docker_agent(name)
        if agent:
            # Bind by the canonical agent name, not the topic's casing.
            agent_name = agent.name
            session_manager.bind_thread(
                user_id, thread_id, f"docker:{agent_name}", window_name=agent_name
            )
            logger.info(
                "Auto-bound topic to docker agent %r (user=%d, thread=%d)",
                agent_name,
                user_id,
                thread_id,
            )
            try:
                await safe_reply(msg, tr("commands.autobind_docker", name=agent_name))
            except Exception as e:
                logger.debug("auto-bind reply failed: %s", e)
            return True

    # --- 2. Tmux directory match (~/projects/<name>, ~/agents/<name>) ---
    matching_dir = _find_matching_dir_for_topic(name)
    if not matching_dir:
        return False

    return await _auto_bind_to_directory(user_id, thread_id, matching_dir, msg, context)


def _display_home_path(path: Path) -> str:
    """Render ``path`` with ``$HOME`` collapsed to ``~`` for user-facing text."""
    try:
        return "~/" + str(path.relative_to(Path.home()))
    except ValueError:
        return str(path)


async def _auto_bind_to_directory(
    user_id: int,
    thread_id: int,
    matching_dir: Path,
    msg: Message,
    context: ContextTypes.DEFAULT_TYPE,
) -> bool:
    """Bind ``thread_id`` to ``matching_dir`` (session picker, or fresh window).

    The directory-resolution half shared by the name-based auto-bind and the
    learned ``thread_directory_memory`` rebind. The topic's name is never
    touched — it is the user's label (a window-name dedup like ``demo-api-2``
    stays internal). Records the directory in memory up front so the topic
    re-resolves here next time regardless of its current name.
    """
    # A container agent's workspace gets the hint, not a picker that could
    # only end in a refusal (bot._create_and_bind_window guards the same).
    owner = session_manager.docker_agent_for_dir(str(matching_dir))
    if owner:
        await safe_reply(msg, tr("bot.docker_agent_dir", agent=owner))
        return True

    # The picker opens on the runtime this topic last ran (a codex topic comes
    # back with codex's sessions listed, not Claude's); never-bound topics take
    # the default. A remembered runtime whose CLI is gone degrades to the
    # default rather than listing sessions of something that can't start.
    remembered_rt = session_manager.get_remembered_runtime(user_id, thread_id)
    rt = get_runtime(remembered_rt) if remembered_rt else default_runtime()
    if not rt.is_available():
        logger.warning(
            "Auto-bind: runtime %s unavailable for thread %d — using default",
            rt.name,
            thread_id,
        )
        rt = default_runtime()
    # Only the FOLDER is remembered here. The runtime is recorded when a window
    # actually starts (bot._create_and_bind_window) — writing it now would
    # re-arm the memory of a topic that hasn't chosen yet.
    session_manager.record_thread_directory(user_id, thread_id, str(matching_dir))
    shown = _display_home_path(matching_dir)
    sessions, own = await sessions_for_topic(rt, str(matching_dir), user_id, thread_id)

    # ALWAYS the picker — resolving the FOLDER is automatic, starting a session
    # in it never is. Even with nothing to resume the picker is the choice that
    # matters: «➕ New session — <agent>», the «🤖 Agent ▾» switcher, and
    # «📂 Change folder» for when the name resolved to the wrong directory.
    # State below is the shape _handle_session_{select,new,cancel} already
    # consume, so the picker callbacks work unchanged.
    if context.user_data is not None:
        context.user_data[STATE_KEY] = STATE_SELECTING_SESSION
        context.user_data[SESSIONS_KEY] = sessions
        context.user_data[PICKER_RUNTIME_KEY] = rt.name
        context.user_data["_selected_path"] = str(matching_dir)
        context.user_data["_pending_thread_id"] = thread_id
    text, keyboard = build_session_picker(sessions, str(matching_dir), rt.name, own)
    try:
        await safe_reply(msg, text, reply_markup=keyboard)
    except Exception as e:
        # The picker never reached the chat, so the state above describes a
        # widget nobody can see: every following message bounced with «use the
        # picker above» and the topic had no way out. Drop it — the next
        # message re-resolves the folder and draws the picker again.
        logger.warning(
            "Auto-bind: session picker not delivered for %s (thread=%d): %s",
            shown,
            thread_id,
            e,
        )
        if context.user_data is not None:
            clear_session_picker_state(context.user_data)
            context.user_data.pop("_selected_path", None)
            context.user_data.pop("_pending_thread_id", None)
            context.user_data.pop("_pending_thread_text", None)
        return False
    logger.info(
        "Auto-bind: showed session picker for %s (%d sessions, user=%d, thread=%d)",
        shown,
        len(sessions),
        user_id,
        thread_id,
    )
    return True


async def topic_created_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Auto-bind a freshly created topic when its name matches a known target.

    Delegates to ``_try_auto_bind_topic`` which handles both docker-agent
    and tmux-directory matches.

    Without this the user goes through window picker → directory browser →
    session picker on every new topic.

    For topics created while kikubot was offline the ``forum_topic_created``
    service message was already consumed by Telegram — those need to be
    renamed (handled by ``topic_edited_handler``) or fall back to the
    existing dir-browser flow on first message.
    """
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return

    msg = update.message
    if not msg or not msg.forum_topic_created:
        return

    name = (msg.forum_topic_created.name or "").strip()
    if not name:
        return

    thread_id = get_thread_id(update)
    if thread_id is None:
        return

    # Capture group chat_id so outbound messages reach this topic.
    # Both auto-bind branches need it; do it once up front.
    chat = update.effective_chat
    if chat and chat.id != user.id:
        session_manager.set_group_chat_id(user.id, thread_id, chat.id)
    # Its exact title: a ➕/🌳 topic made from this one starts with it.
    session_manager.set_topic_title(user.id, thread_id, name)

    await _try_auto_bind_topic(user.id, thread_id, name, msg, context)


async def topic_edited_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle topic rename — sync new name to tmux window and internal state."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return

    msg = update.message
    if not msg or not msg.forum_topic_edited:
        return

    new_name = msg.forum_topic_edited.name
    if new_name is None:
        return

    thread_id = get_thread_id(update)
    if thread_id is None:
        return

    # The new name is what the topic's agent goes by from now on: in this
    # window and in every later one (topic_window_name), so a revive or a
    # restart can't bring the old name back. Recorded unbound too, since
    # the Bot API never tells us a topic's name again. «P ✚ x» and «➕ P-x»
    # both name the agent «P-x» (topic_titles).
    session_manager.set_topic_title(user.id, thread_id, new_name.strip())
    name = topic_titles.agent_name(new_name)
    if name:
        session_manager.set_topic_agent_name(user.id, thread_id, name)

    wid = session_manager.get_window_for_thread(user.id, thread_id)
    if not wid:
        logger.debug(
            "Topic edited: no binding (user=%d, thread=%d)", user.id, thread_id
        )
        return

    new_name = session_manager.topic_window_name(user.id, thread_id) or new_name
    old_name = session_manager.get_display_name(wid)
    # Docker bindings don't have a tmux window on the host — only update
    # the display-name map. Tmux bindings get the tmux window rename too.
    if not session_manager._is_docker_binding(wid):
        await tmux_manager.rename_window(wid, new_name)
    session_manager.update_display_name(wid, new_name)
    logger.info(
        "Topic renamed: '%s' -> '%s' (window=%s, user=%d, thread=%d)",
        old_name,
        new_name,
        wid,
        user.id,
        thread_id,
    )


async def forward_command_handler(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Forward any non-bot command as a slash command to the active Claude Code session."""
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    if not update.message:
        return

    thread_id = get_thread_id(update)

    chat = update.effective_chat
    if chat and chat.type in ("group", "supergroup"):
        session_manager.set_group_chat_id(user.id, thread_id, chat.id)

    cmd_text = update.message.text or ""
    cc_slash = cmd_text.split("@")[0]
    wid = session_manager.resolve_window_for_thread(user.id, thread_id)
    if not wid:
        await safe_reply(update.message, tr("fwd.no_session"))
        return

    display = session_manager.get_display_name(wid)
    logger.info(
        "Forwarding command %s to window %s (user=%d)", cc_slash, display, user.id
    )
    await update.message.chat.send_action(ChatAction.TYPING)
    success, message = await session_manager.send_to_window(wid, cc_slash)
    if success:
        await safe_reply(update.message, tr("fwd.sent", name=display, cmd=cc_slash))
        if cc_slash.strip().lower() == "/clear":
            logger.info("Clearing session for window %s after /clear", display)
            session_manager.clear_window_session(wid)
    else:
        await safe_reply(update.message, f"❌ {message}")


async def unsupported_content_handler(
    update: Update,
    _context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Reply to a message kind no handler takes (a story, a game, paid media)."""
    if not update.message:
        return
    user = effective_user(update)
    if not user or not is_user_allowed(user.id):
        return
    logger.debug("Unsupported content from user %d", user.id)
    await safe_reply(update.message, tr("media.unsupported"))


async def menu_button_dispatcher(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Route taps on the old menu keyboard's buttons to slash commands.

    That keyboard is gone (``pending_menu_removal``), but stays on screen in a
    topic until kikubot's next message there removes it; a tap meanwhile must
    not reach the agent as text. Buttons send their visible label as plain
    text (e.g. "🖥️ Server").
    Target commands must be resilient to plain text — restart_command
    ignores text that doesn't start with a slash, the rest don't parse it.
    """
    if not update.message or not update.message.text:
        return
    text = update.message.text
    if text == tr("menu.server"):
        await status_command(update, context)
    elif text == tr("menu.agent"):
        await commands_command(update, context)
