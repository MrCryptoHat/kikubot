"""Terminal status line polling for thread-bound windows.

Provides background polling of terminal status lines for all active users:
  - Detects Claude Code status (working, waiting, etc.)
  - Detects interactive UIs (permission prompts) not triggered via JSONL
  - Updates status messages in Telegram
  - Polls thread_bindings (each topic = one window)
  - Backstop probe of topic existence via unpin_all_forum_topic_messages
    (silent no-op when no pins → Topic_id_invalid for a deleted topic →
    purge_deleted_topic). One topic per TOPIC_CHECK_INTERVAL, round-robin, in
    background_context() — that call is a chat-management endpoint Telegram
    rate-limits, and a 429 on *any* request makes AIORateLimiter's RetryAfter
    pause every other send, so it must never burst. Active topics' deletions
    are caught immediately by the queue worker (a real send bounces with
    Topic_id_invalid → same purge_deleted_topic); this probe only covers idle
    topics with no traffic at all.
  - Janitor for orphan tmux windows: any non-__main__ window with no thread
    binding is killed after ORPHAN_WINDOW_GRACE. Closes the gap when topics
    were deleted while kikubot was offline (Topic_id_invalid probe never fires)
    or when bind_thread overwrote a previous binding without killing the old
    window.

Key components:
  - STATUS_POLL_INTERVAL: Polling frequency (1 second)
  - TOPIC_CHECK_INTERVAL: Topic existence probe frequency (60 seconds)
  - ORPHAN_WINDOW_GRACE: Delay before killing an unbound window (90 seconds)
  - STALE_BINDING_GRACE: How long a bound window must be missing from tmux
    before its topic is unbound (5 seconds; never on a failed read)
  - status_poll_loop: Background polling task
  - update_status_message: Poll and enqueue status updates
"""

import asyncio
import logging
import time

from telegram import Bot
from telegram.error import BadRequest, RetryAfter

from .. import agent_status
from ..config import config
from ..i18n import tr
from ..rate_limiter import background_context
from ..session import session_manager
from ..utils import same_dir
from ..terminal_parser import (
    detect_model_switch,
    extract_interactive_content,
    is_interactive_ui,
)
from ..tmux_manager import TmuxReadError, TmuxWindow, tmux_manager
from . import quiet_turn
from .agent_restart import (
    ReviveError,
    docker_revive_options,
    is_restarting,
    offer_docker_revive,
    revive_docker_agent,
)
from .reaction_emit import maybe_fire as fire_reaction_ack
from .interactive_ui import (
    clear_interactive_msg,
    get_interactive_widget_name,
    get_interactive_window,
    handle_interactive_ui,
)
from .cleanup import clear_topic_state, purge_deleted_topic
from .message_queue import get_message_queue
from .message_sender import is_topic_gone_error, safe_send

logger = logging.getLogger(__name__)

# Status polling interval
STATUS_POLL_INTERVAL = 1.0  # seconds - faster response (rate limiting at send layer)

# Topic existence probe: one bound topic gets probed every this many seconds,
# round-robin (so with N topics each is probed every N*TOPIC_CHECK_INTERVAL s).
# Only a backstop for idle topics — an active topic's deletion is caught
# immediately when a send to it bounces with Topic_id_invalid (queue worker).
TOPIC_CHECK_INTERVAL = 180.0  # seconds
# Worktree topics get their own, much faster round-robin — one worktree topic
# per this interval — so a hard-deleted worktree agent is reclaimed in
# N*WT_TOPIC_CHECK_INTERVAL instead of N*TOPIC_CHECK_INTERVAL. ONE per tick,
# never all of them: every probe spends the supergroup's flood budget, and
# six worktree topics probed every 10 s (36 calls/min) kept the whole chat
# under a rolling 429 that froze every send in the bot (2026-10-29).
WT_TOPIC_CHECK_INTERVAL = 10.0  # seconds

# Agent health check interval
AGENT_HEALTH_CHECK_INTERVAL = 30.0  # seconds

# Self-update canary: agent CLIs update themselves in place (codex silently),
# and every TUI anchor — busy counter, /status box, diff crop, menu chrome —
# is pinned to the version its patterns were captured on. Probe `--version`
# this often; on a change, warn loudly instead of letting the anchors drift.
# First probe runs shortly after boot (catches an update that happened while
# the bot was down).
RUNTIME_VERSION_CHECK_INTERVAL = 6 * 3600.0  # seconds
_FIRST_VERSION_CHECK_DELAY = 120.0  # seconds after boot

# Track agent down state: window_id -> monotonic time when first detected dead
_agent_down_since: dict[str, float] = {}

# Grace period before killing dead window (allows for /restart)
DEAD_WINDOW_GRACE = 30.0  # seconds
# A window this young isn't judged at all: its shell still holds the terminal
# while it starts up, before it runs the agent. Judged anyway, a codex launch
# on a busy Mac drew a false «agent stopped» (2026-11-11).
LAUNCH_GRACE_SEC = 15.0

# Track orphan window state: window_id -> monotonic time when first seen unbound.
# Long enough to cover the gap between create_window and bind_thread inside the
# directory-browser flow, so a freshly-created window isn't reaped before its
# topic gets bound.
_orphan_since: dict[str, float] = {}
ORPHAN_WINDOW_GRACE = 90.0  # seconds

# Stale-binding cleanup: window_id -> monotonic time tmux first answered
# without the bound window. The topic is unbound only after the window has been
# missing from every listing for STALE_BINDING_GRACE. An unbind is the first
# half of a kill: ORPHAN_WINDOW_GRACE later the janitor reaps the now-unbound
# window. When one bad read unbound a live window, that killed 21 working
# agents (2026-10-20 to 11-05).
_window_absent_since: dict[str, float] = {}
STALE_BINDING_GRACE = 5.0  # seconds

# Zero-bindings guard episode: monotonic time when "agent windows alive but no
# thread bindings" was first seen (None = condition absent), plus whether the
# episode's single warning already fired. The condition is normal for a moment
# during the very first bind (window exists before bind_thread lands), so the
# warning waits out ORPHAN_WINDOW_GRACE and fires once per episode — not every
# poll tick.
_zero_bindings_since: float | None = None
_zero_bindings_warned = False

# After a reply lands, a running turn's «typing» comes back once this passes:
# long enough for the turn's end event to arrive when that reply was its last
# (else «typing» would flash up under the final answer).
TYPING_AFTER_REPLY_HOLD = 2.0
_reply_landed: dict[tuple[int, int], float] = {}


def note_reply_sent(user_id: int, thread_id: int | None) -> None:
    """A message reached the topic: Telegram cleared its «typing»."""
    tkey = (user_id, thread_id or 0)
    _reply_landed[tkey] = time.monotonic()
    _typing_last_sent.pop(tkey, None)  # send again as soon as the hold ends


# Typing heartbeat throttle: re-send "typing" at most this often per topic.
# Telegram's typing status lasts ~5s and Telegram explicitly says not to send
# it more often than every 5s; refresh just under that. (key = (user_id,
# thread_id or 0) → monotonic time of last send.)
TYPING_HEARTBEAT_INTERVAL = 4.0  # seconds
_typing_last_sent: dict[tuple[int, int], float] = {}

# Rising-edge dedup for the safeguard model-switch notice: True while the notice
# is on this window's pane (so the 1s poll notifies once, not every tick),
# re-armed when it scrolls off so a later switch is announced again. Keyed by
# binding value (window_id / "docker:<agent>").
_model_switch_seen: dict[str, bool] = {}


# Rising-edge dedup for the "your sibling agent is down" notice, keyed by
# binding: tell the user once, re-arm when it's back up.
_sibling_down_seen: dict[str, bool] = {}


# Silent auto-revive (KIKUBOT_AUTO_RESUME_AGENTS): monotonic time of the last
# attempt per binding. One try per AUTO_REVIVE_RETRY, so an agent that dies
# right after launch falls back to the offer instead of a relaunch loop.
_auto_revive_tried: dict[str, float] = {}
AUTO_REVIVE_RETRY = 600.0  # seconds
# The same for host windows, keyed by topic: each revive makes a new window id.
_dead_revive_tried: dict[tuple[int, int], float] = {}


async def _auto_revive_sibling(window_id: str) -> bool:
    """Bring a sibling that died with its container back on its own session.

    Silent by design: a container restart should look like nothing happened.
    Only its OWN last conversation is resumed — with none known, starting a
    blank one behind the user's back would be a surprise, so that case (and
    any failure) falls back to the offer. True iff the agent is running again.
    """
    now = time.monotonic()
    if now - _auto_revive_tried.get(window_id, -AUTO_REVIVE_RETRY) < AUTO_REVIVE_RETRY:
        return False
    _auto_revive_tried[window_id] = now
    last, _ = await docker_revive_options(window_id)
    if last is None:
        return False
    try:
        await revive_docker_agent(
            window_id, session_id=last.session_id, only_if_down=True
        )
    except ReviveError as e:
        logger.info("Auto-resume of %s failed: %s", window_id, e.key)
        return False
    except Exception:  # noqa: BLE001 — best-effort; the offer is the fallback
        logger.exception("Auto-resume of %s failed", window_id)
        return False
    logger.info("Auto-resumed %s on session %s", window_id, last.session_id)
    return True


async def _revive_dead_window(bot: Bot, window_id: str, display: str) -> bool:
    """Relaunch the topic agent whose window died, on its own session. Silent.

    Called after the grace with the dead window already killed: the topic's
    binding still names it, so ``revive_topic_agent`` resumes exactly the
    session that window ran (its window_state) and rebinds the topic. True
    iff the agent is back; on failure the operator's notifications chat (if
    any) hears about it and the caller falls back to closing the topic.
    """
    from .agent_restart import revive_topic_agent

    for uid, tid, wid in list(session_manager.iter_thread_bindings()):
        if wid != window_id:
            continue
        # An agent that dies right after launch would otherwise be revived
        # every grace period forever; the second death closes the topic's
        # window the usual way instead.
        now = time.monotonic()
        for key, at in list(_dead_revive_tried.items()):
            if now - at >= AUTO_REVIVE_RETRY:
                del _dead_revive_tried[key]  # past its window: nothing to cap
        last = _dead_revive_tried.get((uid, tid), -AUTO_REVIVE_RETRY)
        if now - last < AUTO_REVIVE_RETRY:
            logger.warning("Dead window %s died again soon after a revive", display)
            return False
        _dead_revive_tried[(uid, tid)] = now
        try:
            new_wid, _ = await revive_topic_agent(uid, tid)
        except Exception as e:  # noqa: BLE001 — fall back to the old close path
            key = getattr(e, "key", str(e))
            logger.warning("Auto-resume of dead window %s failed: %s", display, key)
            if config.notifications_chat_id:
                with background_context():
                    await safe_send(
                        bot,
                        config.notifications_chat_id,
                        tr("spoll.auto_resume_failed", name=display, err=key),
                    )
            return False
        logger.info("Auto-resumed dead window %s as %s", display, new_wid)
        return True
    return False


async def _notify_dead_sibling(
    bot: Bot, window_id: str, thread_id: int | None, user_id: int
) -> None:
    """Bring a dead sibling back, or tell the topic once that it's down.

    A sibling the user stopped (⏹) stays down and quiet — the stop's own
    confirmation already said so, and repeating it after every bot restart
    was noise. One that died with its container comes back silently when
    KIKUBOT_AUTO_RESUME_AGENTS is on; while the container itself is still
    restarting there is nothing to say yet.
    """
    if not session_manager.is_docker_sub_agent(window_id):
        return
    # A restart kills the session before starting it again: that gap is not
    # a death, and a revive from here would put the old session back.
    if is_restarting(window_id) or session_manager.send_lock(window_id).locked():
        return
    if await session_manager.docker_agent_running(window_id):
        _sibling_down_seen.pop(window_id, None)  # alive again — re-arm
        return
    if _sibling_down_seen.get(window_id):
        return
    if window_id in session_manager.stopped_docker_agents:
        return
    if config.auto_resume_agents:
        from ..docker_driver import docker_driver

        target = session_manager.resolve_docker_target(window_id)
        if target is not None and not await docker_driver.is_container_alive(
            target.agent.container
        ):
            return
        if await _auto_revive_sibling(window_id):
            return
    _sibling_down_seen[window_id] = True
    try:
        # The notice carries the way back with it. Pointing at «🔄 Restart in
        # the 👾 panel» (the old copy) was a dead end: the panel opens on a
        # pane capture, which is exactly what a dead agent can't give.
        await offer_docker_revive(
            bot,
            session_manager.resolve_chat_id(user_id, thread_id),
            thread_id,
            window_id,
        )
    except Exception as e:  # noqa: BLE001 — a notice is best-effort
        logger.debug("sibling-down notice failed for %s: %s", window_id, e)


async def _typing_heartbeat(
    bot: Bot, user_id: int, thread_id: int | None, window_id: str
) -> None:
    """Send «typing» to the topic, at most every TYPING_HEARTBEAT_INTERVAL."""
    tkey = (user_id, thread_id or 0)
    now = time.monotonic()
    if now - _typing_last_sent.get(tkey, 0.0) < TYPING_HEARTBEAT_INTERVAL:
        return
    _typing_last_sent[tkey] = now
    try:
        chat_id = session_manager.resolve_chat_id(user_id, thread_id)
        await bot.send_chat_action(
            chat_id=chat_id,
            action="typing",
            message_thread_id=thread_id,
        )
        logger.debug("typing heartbeat sent (thread=%s, %s)", thread_id, window_id)
    except Exception as e:
        # Swallowed by design (typing is best-effort), but silently
        # eating it made a broken heartbeat undiagnosable — log it.
        logger.debug("typing heartbeat failed (thread=%s): %s", thread_id, e)


async def update_status_message(
    bot: Bot,
    user_id: int,
    window_id: str,
    thread_id: int | None = None,
    skip_status: bool = False,
) -> None:
    """Poll terminal and check for interactive UIs and status updates.

    UI detection always happens regardless of skip_status. When skip_status=True,
    only UI detection runs (used when message queue is non-empty to avoid
    flooding the queue with status updates).

    Also detects permission prompt UIs (not triggered via JSONL) and enters
    interactive mode when found.
    """
    # Typing heartbeat — driven by the generation flag, independent of tmux
    # pane state so docker bindings (which don't have a host tmux window) get
    # the same indicator. Set on user input, refreshed by every inbound JSONL
    # event, cleared on final assistant text / interactive UI / stale-after.
    # Re-sent at most every TYPING_HEARTBEAT_INTERVAL per topic (the status
    # lasts ~5s; sending it every 1s poll would just waste rate budget).
    if session_manager.is_generating(window_id):
        await _typing_heartbeat(bot, user_id, thread_id, window_id)

    # Capture pane via session_manager so the same UI-detection logic
    # works for both tmux ("@<id>") and docker ("docker:<agent>") bindings.
    # Without this, AskUserQuestion / ExitPlanMode rendered inside a
    # docker agent never produced a Telegram notification — the JSONL only
    # records the tool_use after the user answers, and host-side
    # tmux_manager has no window for a docker binding.
    captured_at = time.monotonic()
    pane_text = await session_manager.capture_pane(window_id)
    agent_status.note_pane(window_id, pane_text)
    if pane_text and session_manager._is_docker_binding(window_id):
        session_manager.note_docker_agent_running(window_id, captured_at)
    if not pane_text:
        # Tmux window gone, docker container down, or transient capture
        # failure — nothing to inspect this tick. For a SIBLING agent this is
        # also the only sign it died: its session lives inside a container that
        # is still perfectly healthy (a `docker restart` recreates the
        # entrypoint's agent but none of the siblings), so nothing else would
        # ever notice, and its topic would just go quiet.
        await _notify_dead_sibling(bot, window_id, thread_id, user_id)
        return

    # Reaction-ack: fire the pending 👀 once this window's input queue drains —
    # i.e. a message armed on delivery is now taken into the agent's context, not
    # left buffered behind a running turn. No-op unless something is armed.
    await fire_reaction_ack(
        bot,
        window_id,
        has_queue=session_manager.agent_has_queued_input(window_id, pane_text),
    )

    # Safeguard model-switch notice — Fable 5 (etc.) silently downgrades to a
    # fallback model when its safeguards flag a message, printing a notice into
    # the transcript only (never the JSONL, so the monitor can't surface it).
    # Catch it off the live pane and tell the user at once. Rising-edge dedup
    # per window: notify once while the notice is on screen, re-arm when it
    # scrolls off. Runs before the interactive-UI early returns so it fires for
    # both tmux and docker bindings.
    switched_to = detect_model_switch(pane_text)
    if switched_to is not None:
        if not _model_switch_seen.get(window_id):
            _model_switch_seen[window_id] = True
            try:
                chat_id = session_manager.resolve_chat_id(user_id, thread_id)
                await safe_send(
                    bot,
                    chat_id,
                    tr(
                        "spoll.model_switched",
                        model=switched_to or tr("spoll.model_switched_fallback"),
                    ),
                    message_thread_id=thread_id,
                )
            except Exception as e:
                logger.debug("Model-switch notice send failed for %s: %s", window_id, e)
    else:
        _model_switch_seen.pop(window_id, None)

    interactive_window = get_interactive_window(user_id, thread_id)
    should_check_new_ui = True

    if interactive_window == window_id:
        # User is in interactive mode for THIS window
        shown = extract_interactive_content(pane_text)
        if shown is not None:
            # Interactive UI still showing — Claude is waiting for user, not
            # working. Clear the generation flag so typing drops immediately.
            session_manager.mark_idle(window_id)
            # A widget that changed IDENTITY under us (sign-in URL screen →
            # "Login successful. Press Enter to continue…", which no keypress
            # of ours triggered) gets one repaint, otherwise the ⏎ button sits
            # under a picture of a screen that is gone. Same-widget redraws
            # (cursor moves, spinners) are deliberately left alone — repainting
            # those every tick would be a photo upload per second.
            if shown.name != get_interactive_widget_name(user_id, thread_id):
                await handle_interactive_ui(bot, user_id, window_id, thread_id)
            return
        # Interactive UI gone — clear interactive mode, fall through to status check.
        # Don't re-check for new UI this cycle (the old one just disappeared).
        await clear_interactive_msg(user_id, bot, thread_id)
        should_check_new_ui = False
    elif interactive_window is not None:
        # User is in interactive mode for a DIFFERENT window (window switched)
        # Clear stale interactive mode
        await clear_interactive_msg(user_id, bot, thread_id)

    # Check for permission prompt (interactive UI not triggered via JSONL)
    # ALWAYS check UI, regardless of skip_status
    if should_check_new_ui and is_interactive_ui(pane_text):
        logger.debug(
            "Interactive UI detected in polling (user=%d, window=%s, thread=%s)",
            user_id,
            window_id,
            thread_id,
        )
        # Prompt waiting for user → not working. Stop typing.
        session_manager.mark_idle(window_id)
        await handle_interactive_ui(bot, user_id, window_id, thread_id)
        return

    # «Typing» for the whole turn: while the agent works by its screen or by
    # its turn events (turn_state.py) — a long command, thinking, an API
    # retry — not only while the transcript moves. A widget waiting for the
    # user returned above, so a question never shows «typing».
    tkey = (user_id, thread_id or 0)
    held = time.monotonic() - _reply_landed.get(tkey, 0.0) < TYPING_AFTER_REPLY_HOLD
    if not held and session_manager.is_agent_working(window_id, pane_text):
        await _typing_heartbeat(bot, user_id, thread_id, window_id)

    # Normal status line check — skip if queue is non-empty, or if this
    # is a docker binding (their UX is the agent's own message stream +
    # browser_live dashboard; no Claude-Code bottom-bar status in chat).
    if skip_status or session_manager._is_docker_binding(window_id):
        return

    # Status spinner has been removed: parsing parse_status_line(pane_text)
    # and publishing "✻ Cooked for 12s · Bash(...)" into the topic put a
    # visible message in the chat for every tool the agent ran. The user
    # didn't want tool plumbing in the chat at all — typing… indicator
    # and /screenshot cover "is the agent alive" without inviting tool
    # names into history. Cleanup paths above (None enqueues for pane-
    # capture-failed and interactive-UI transitions) still run so any
    # lingering status message from a previous deploy gets torn down.


async def _poll_one_binding(bot: Bot, user_id: int, thread_id: int, wid: str) -> None:
    """Run one binding's status-poll step. Exceptions are logged, not raised.

    Extracted so the main loop can fan out across all bindings via
    asyncio.gather — serialising these calls meant a single slow
    capture_pane stalled every other topic's status refresh.
    """
    try:
        # Stale-binding cleanup is tmux-only — docker bindings have no
        # host tmux window to look up, and their liveness is the
        # container's liveness (handled elsewhere). For docker we still
        # want to fall through to update_status_message so interactive
        # UI prompts (AskUserQuestion / ExitPlanMode) inside the
        # container's tmux pane get detected and surfaced as a Telegram
        # photo — without this poll the JSONL records nothing until the
        # user has already answered.
        if not session_manager._is_docker_binding(wid):
            try:
                w = await tmux_manager.find_window_by_id(wid)
            except TmuxReadError:
                return  # presence unknown; tmux_manager logged why
            if w:
                _window_absent_since.pop(wid, None)
            else:
                now = time.monotonic()
                first_absent = _window_absent_since.setdefault(wid, now)
                if now - first_absent < STALE_BINDING_GRACE:
                    return
                _window_absent_since.pop(wid, None)
                session_manager.unbind_lost_window(user_id, thread_id)
                await clear_topic_state(user_id, thread_id, bot)
                logger.info(
                    "Cleaned up stale binding: user=%d thread=%d window_id=%s",
                    user_id,
                    thread_id,
                    wid,
                )
                return

        # UI detection happens unconditionally in update_status_message.
        # Status enqueue is skipped inside update_status_message when
        # interactive UI is detected (returns early) or when this
        # topic's queue is non-empty. With per-topic sharding we look
        # up the queue for THIS topic only — other topics' pending
        # tasks no longer suppress this topic's status poll.
        queue = get_message_queue(user_id, thread_id)
        skip_status = queue is not None and not queue.empty()

        await update_status_message(
            bot,
            user_id,
            wid,
            thread_id=thread_id,
            skip_status=skip_status,
        )
    except Exception as e:
        logger.debug(
            "Status update error for user %d thread %d: %s", user_id, thread_id, e
        )


async def _probe_topic_alive(bot: Bot, user_id: int, thread_id: int, wid: str) -> None:
    """Backstop topic-existence probe for one bound topic.

    Uses ``reopen_forum_topic`` because it is the only side-effect-free call
    that actually distinguishes a deleted topic: empirically
    ``unpin_all_forum_topic_messages`` and ``send_chat_action`` return OK even
    for a hard-deleted topic (so the old unpin probe never detected deletions —
    an idle deleted worktree was never reclaimed). ``reopen_forum_topic`` on a
    live *open* topic is a no-op that raises ``Topic_not_modified`` (not a gone
    marker → ignored); on a deleted topic it raises ``Topic_id_invalid`` →
    ``purge_deleted_topic``. Every bound topic is open (closing one unbinds it),
    so reopen never has a visible effect here.

    This is a *backstop* for idle topics: an active topic's deletion is caught
    immediately when a real send bounces (queue worker → same purge). Called in
    ``background_context()`` — a chat-management call Telegram rate-limits, and a
    429 on *any* request pauses every other send during the RetryAfter window,
    so it must never burst.
    """
    try:
        with background_context():
            await bot.reopen_forum_topic(
                chat_id=session_manager.resolve_chat_id(user_id, thread_id),
                message_thread_id=thread_id,
            )
    except BadRequest as e:
        # Shared gone-detector (Topic_id_invalid / message thread not found,
        # case-insensitive). Topic_not_modified (live open topic) is NOT a gone
        # marker → ignored.
        if is_topic_gone_error(e):
            await purge_deleted_topic(bot, user_id, thread_id, wid)
        else:
            logger.debug("Topic probe non-gone result for %s: %s", wid, e)
    except Exception as e:
        logger.debug("Topic probe error for %s: %s", wid, e)


async def _check_runtime_versions(bot: Bot) -> None:
    """Self-update canary: compare each installed runtime's `--version` with
    the persisted last-seen value; on a bump, WARN + push to the notifications
    chat (if configured). See RUNTIME_VERSION_CHECK_INTERVAL for the why.
    """
    from ..config import config
    from ..runtimes import RUNTIMES

    for rt in RUNTIMES.values():
        try:
            if not rt.is_available():
                continue
            version = await rt.cli_version()
            if not version:
                continue
            prev = session_manager.note_runtime_version(rt.name, version)
            if prev is None:
                continue
            logger.warning(
                "%s CLI self-updated: %r -> %r — TUI anchors (busy counter, "
                "/status box, diff crop, menu chrome) are pinned to the old "
                "layout; re-verify them against the new build.",
                rt.display_name,
                prev,
                version,
            )
            if config.notifications_chat_id:
                with background_context():
                    await safe_send(
                        bot,
                        config.notifications_chat_id,
                        tr(
                            "runtime.version_changed",
                            agent=rt.display_name,
                            old=prev,
                            new=version,
                        ),
                    )
        except Exception as e:  # noqa: BLE001 — canary must never kill the poll loop
            logger.debug("Runtime version check failed for %s: %s", rt.name, e)


async def _refresh_model_menus() -> None:
    """Ask each agent CLI for its model menu, which the status sheet offers."""
    from ..agent_status import note_models
    from ..runtimes import RUNTIMES

    for rt in RUNTIMES.values():
        try:
            note_models(rt.name, await rt.list_models())
        except Exception as e:  # noqa: BLE001 — the picker has a fallback
            logger.debug("Model menu of %s unavailable: %s", rt.name, e)


async def _report_unknown_screens(bot: Bot) -> None:
    """Tell the notifications chat about screens the parser can't read yet
    (screen_canary.py): once per shape, a few a day at most."""
    from ..config import config
    from .. import screen_canary
    from ..runtimes import get_runtime

    if not config.notifications_chat_id:
        return
    try:
        for entry in screen_canary.take_unsent():
            rt = get_runtime(entry.get("runtime") or "claude")
            version = session_manager.runtime_versions.get(rt.name, "")
            with background_context():
                await safe_send(
                    bot,
                    config.notifications_chat_id,
                    tr(
                        f"canary.{entry.get('kind') or 'status'}",
                        agent=f"{rt.display_name} {version}".strip(),
                        sample=entry.get("sample", ""),
                    ),
                )
    except Exception as e:  # noqa: BLE001 — canary must never kill the poll loop
        logger.debug("Unknown-screen report failed: %s", e)


async def _give_window_back(
    bot: Bot, window: TmuxWindow, user_id: int, thread_id: int
) -> bool | None:
    """Bind a live unbound window back to the topic it was lost from.

    Says so in the topic first, and that send doubles as the check that the
    topic still exists: a deleted one gets nothing bound to it. True = bound,
    False = the topic is gone, None = Telegram is rate-limiting, try later.
    """
    try:
        await safe_send(
            bot,
            session_manager.resolve_chat_id(user_id, thread_id),
            tr("spoll.window_reclaimed", name=window.window_name),
            message_thread_id=thread_id,
        )
    except RetryAfter:
        return None
    except BadRequest as e:
        if is_topic_gone_error(e):
            return False
        raise
    session_manager.bind_thread(user_id, thread_id, window.window_id)
    logger.warning(
        "Window %s (%s) had lost its topic but is alive — rebound to thread %d",
        window.window_id,
        window.window_name,
        thread_id,
    )
    return True


async def _orphan_janitor(bot: Bot) -> None:
    """One pass of the orphan-window janitor (see the module docstring).

    Before anything is reaped, a live window that lost its topic goes back to
    it (_give_window_back): at once when the unbind left a record
    (SessionManager.take_lost_window), and as the last check before a kill
    when the topic still remembers running this agent in this folder
    (SessionManager.topic_remembering_window).
    """
    global _zero_bindings_since, _zero_bindings_warned
    # Orphan window janitor — any non-__main__ tmux window with no thread
    # binding is stale (topic deleted while bot was offline, leftover from
    # a re-bind, or a window created in tmux outside the bot). Kill it
    # after ORPHAN_WINDOW_GRACE so a single iteration in the brief window
    # between create_window and bind_thread cannot trigger a kill.
    try:
        all_windows = await tmux_manager.list_windows()
        live_ids = {w.window_id for w in all_windows}
        bound_wids = {wid for _, _, wid in session_manager.iter_thread_bindings()}
        # A window unbound because it looked gone, alive after all: back to
        # its topic at once, before any reaping (and before the
        # zero-bindings guard — its own topic may be the only one).
        for w in all_windows:
            if w.window_id in bound_wids:
                continue
            owner = session_manager.take_lost_window(w.window_id, w.window_name)
            if owner and await _give_window_back(bot, w, *owner):
                bound_wids.add(w.window_id)
                _orphan_since.pop(w.window_id, None)
        now = time.monotonic()
        agent_windows = [w for w in all_windows if w.window_name != "__main__"]
        if agent_windows and not bound_wids:
            # Zero bindings while agent windows are alive smells like a
            # lost/corrupt state.json, not N simultaneously orphaned
            # topics — reaping on that signal would kill every live
            # agent 90s after a single bad state write. It is also the
            # normal transient during the very first bind (create_window
            # precedes bind_thread), so only warn once the episode
            # outlives the grace — and only once, not every poll tick.
            if _zero_bindings_since is None:
                _zero_bindings_since = now
            if (
                not _zero_bindings_warned
                and now - _zero_bindings_since >= ORPHAN_WINDOW_GRACE
            ):
                _zero_bindings_warned = True
                logger.warning(
                    "Orphan janitor: no thread bindings but %d agent "
                    "window(s) alive — skipping reap (possible state loss)",
                    len(agent_windows),
                )
            agent_windows = []
        else:
            _zero_bindings_since = None
            _zero_bindings_warned = False
        for w in agent_windows:
            if w.window_id in bound_wids:
                _orphan_since.pop(w.window_id, None)
                continue
            first_seen = _orphan_since.setdefault(w.window_id, now)
            elapsed = now - first_seen
            if elapsed >= ORPHAN_WINDOW_GRACE:
                # Last check before the kill: a topic that remembers running
                # this agent here. Not when another unbound window shares the
                # folder — which of them was the topic's can't be told.
                shared = any(
                    o is not w
                    and o.window_id not in bound_wids
                    and same_dir(o.cwd, w.cwd)
                    for o in agent_windows
                )
                owner = (
                    None
                    if shared
                    else session_manager.topic_remembering_window(w.window_id, w.cwd)
                )
                if owner:
                    given = await _give_window_back(bot, w, *owner)
                    if given:
                        bound_wids.add(w.window_id)
                        _orphan_since.pop(w.window_id, None)
                    if given is not False:
                        continue  # bound, or rate-limited: try again next pass
                display = w.window_name
                # If this is a worktree window, flag its meta orphaned
                # before reaping — never destroy the worktree/branch here
                # (headless path, no guard). The phase-3 GC reclaims it.
                ws = session_manager.get_window_state(w.window_id)
                if ws and ws.cwd:
                    session_manager.mark_worktree_orphaned_by_path(ws.cwd)
                await tmux_manager.kill_window(w.window_id)
                _orphan_since.pop(w.window_id, None)
                logger.info(
                    "Auto-killed orphan window %s (%s) after %.0fs without binding",
                    w.window_id,
                    display,
                    elapsed,
                )

        stale = [wid for wid in _orphan_since if wid not in live_ids]
        for wid in stale:
            _orphan_since.pop(wid, None)
    except Exception as e:
        logger.debug("Orphan window janitor error: %s", e)


async def status_poll_loop(bot: Bot) -> None:
    """Background task to poll terminal status for all thread-bound windows."""
    logger.info("Status polling started (interval: %ss)", STATUS_POLL_INTERVAL)
    last_topic_check = 0.0
    last_wt_check = 0.0
    # Schedule the first version probe _FIRST_VERSION_CHECK_DELAY after boot.
    last_version_check = (
        time.monotonic() - RUNTIME_VERSION_CHECK_INTERVAL + _FIRST_VERSION_CHECK_DELAY
    )
    topic_probe_pos = 0
    wt_probe_pos = 0
    # Beside the loop: a CLI slow to answer must not hold the first ticks.
    menus = asyncio.create_task(_refresh_model_menus())
    while True:
        try:
            # Periodic topic-existence probe — ONE topic per cycle, round-robin
            # (see _probe_topic_alive for why we don't fan these out).
            now = time.monotonic()
            if now - last_topic_check >= TOPIC_CHECK_INTERVAL:
                last_topic_check = now
                bindings = list(session_manager.iter_thread_bindings())
                if bindings:
                    topic_probe_pos %= len(bindings)
                    await _probe_topic_alive(bot, *bindings[topic_probe_pos])
                    topic_probe_pos += 1

            # Self-update canary (cheap: two --version subprocesses per 6 h).
            if now - last_version_check >= RUNTIME_VERSION_CHECK_INTERVAL:
                last_version_check = now
                await _check_runtime_versions(bot)
                if menus.done():
                    menus = asyncio.create_task(_refresh_model_menus())
            await _report_unknown_screens(bot)

            # Quiet turns (handlers/quiet_turn.py): deliver the outcome of
            # those that ended — cheap, only bindings in one are captured.
            await quiet_turn.poll(bot)

            # Worktree topics: their own faster round-robin, one per tick (see
            # WT_TOPIC_CHECK_INTERVAL for why never all at once).
            if now - last_wt_check >= WT_TOPIC_CHECK_INTERVAL:
                last_wt_check = now
                wt_bindings = [
                    (uid, tid, w)
                    for uid, tid, w in session_manager.iter_thread_bindings()
                    if session_manager.get_worktree_meta(uid, tid) is not None
                ]
                if wt_bindings:
                    wt_probe_pos %= len(wt_bindings)
                    await _probe_topic_alive(bot, *wt_bindings[wt_probe_pos])
                    wt_probe_pos += 1

            # Fan out status updates across all bound topics in parallel.
            # Each _poll_one_binding does its own tmux capture (I/O-bound,
            # offloaded to the default thread pool via to_thread inside
            # tmux_manager); gathering them means N topics no longer serialise
            # behind each other's capture+edit latency, so the poll loop
            # stays close to its 1s cadence even with many open topics.
            poll_bindings = list(session_manager.iter_thread_bindings())
            await asyncio.gather(
                *(
                    _poll_one_binding(bot, user_id, thread_id, wid)
                    for user_id, thread_id, wid in poll_bindings
                ),
                return_exceptions=True,
            )
            # A binding that went away some other way mid-grace.
            bound = {wid for _, _, wid in poll_bindings}
            for wid in [w for w in _window_absent_since if w not in bound]:
                _window_absent_since.pop(wid, None)
        except Exception as e:
            logger.exception(f"Status poll loop error: {e}")

        # Agent health check — detect dead windows, kill after grace period
        try:
            all_windows = await tmux_manager.list_windows()
            live_ids = {w.window_id for w in all_windows}
            # Decided by who holds each pane's terminal, never by process name
            # — see tmux_manager.pane_agent_running for why.
            running_ids = await tmux_manager.agent_running_ids(all_windows)
            for w in all_windows:
                if w.window_name == "__main__":
                    continue
                if w.window_id in running_ids or tmux_manager.launched_within(
                    w.window_id, LAUNCH_GRACE_SEC
                ):
                    # Agent is running (or still starting) — clear any timer
                    _agent_down_since.pop(w.window_id, None)
                    continue

                # Agent is dead (the pane's shell has the terminal back)
                if w.window_id not in _agent_down_since:
                    # First detection — start timer and notify user
                    _agent_down_since[w.window_id] = time.monotonic()
                    if config.auto_resume_agents:
                        # Quiet: it may come back on its own within the grace
                        # (an operator restarting claude to apply an update),
                        # and if not it is revived below — nothing to say yet.
                        continue
                    for uid, tid, wid in list(session_manager.iter_thread_bindings()):
                        if wid == w.window_id:
                            chat_id = session_manager.resolve_chat_id(uid, tid)
                            await safe_send(
                                bot,
                                chat_id,
                                tr(
                                    "spoll.agent_stopped",
                                    name=w.window_name,
                                    grace=int(DEAD_WINDOW_GRACE),
                                ),
                                message_thread_id=tid,
                            )
                            break
                else:
                    # Already tracking — check if grace period expired
                    elapsed = time.monotonic() - _agent_down_since[w.window_id]
                    if elapsed >= DEAD_WINDOW_GRACE:
                        display = w.window_name
                        await tmux_manager.kill_window(w.window_id)
                        _agent_down_since.pop(w.window_id, None)
                        if config.auto_resume_agents and await _revive_dead_window(
                            bot, w.window_id, display
                        ):
                            continue
                        logger.info(
                            "Auto-killed dead window %s (%s) after %.0fs",
                            w.window_id,
                            display,
                            elapsed,
                        )
                        # Unbind and notify
                        for uid, tid, wid in list(
                            session_manager.iter_thread_bindings()
                        ):
                            if wid == w.window_id:
                                session_manager.unbind_thread(uid, tid)
                                await clear_topic_state(uid, tid, bot)
                                chat_id = session_manager.resolve_chat_id(uid, tid)
                                await safe_send(
                                    bot,
                                    chat_id,
                                    tr(
                                        "spoll.window_closed",
                                        name=display,
                                        secs=int(elapsed),
                                    ),
                                    message_thread_id=tid,
                                )
                                break

            # Clean up tracking for windows that no longer exist
            stale = [wid for wid in _agent_down_since if wid not in live_ids]
            for wid in stale:
                _agent_down_since.pop(wid, None)
        except Exception as e:
            logger.debug("Agent health check error: %s", e)

        await _orphan_janitor(bot)

        await asyncio.sleep(STATUS_POLL_INTERVAL)
