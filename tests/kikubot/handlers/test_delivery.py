"""Tests for the shared pre-send pipeline (deliver_user_text).

Pins the guard added for non-AskUserQuestion interactive widgets: plain
text typed into PermissionPrompt/ExitPlanMode is discarded by the TUI
while the trailing Enter activates the highlighted option — i.e. a
permission granted without the user seeing it. The pipeline must block
the send and report which widget is up.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kikubot.handlers import delivery
from kikubot.handlers.delivery import (
    deliver_user_text,
    forward_pending_text,
    held_note,
)
from kikubot.i18n import tr


class TestDeliverUserText:
    @pytest.mark.asyncio
    async def test_blocked_widget_does_not_send(self):
        with (
            patch(
                "kikubot.handlers.delivery.try_route_to_text_option",
                new=AsyncMock(return_value=(False, "blocking_widget:PermissionPrompt")),
            ),
            patch("kikubot.handlers.delivery.session_manager") as sm,
        ):
            sm.send_to_window = AsyncMock()
            status, detail = await deliver_user_text(1, 42, "@5", "да, давай")
            assert (status, detail) == ("blocked_widget", "PermissionPrompt")
            sm.send_to_window.assert_not_called()
            sm.consume_voice_directive.assert_not_called()

    @pytest.mark.asyncio
    async def test_routed_into_ask_question(self):
        with (
            patch(
                "kikubot.handlers.delivery.try_route_to_text_option",
                new=AsyncMock(return_value=(True, None)),
            ),
            patch("kikubot.handlers.delivery.session_manager") as sm,
        ):
            sm.send_to_window = AsyncMock()
            status, _ = await deliver_user_text(1, 42, "@5", "свой вариант")
            assert status == "routed"
            sm.send_to_window.assert_not_called()

    @pytest.mark.asyncio
    async def test_plain_send_with_voice_directive(self):
        with (
            patch(
                "kikubot.handlers.delivery.try_route_to_text_option",
                new=AsyncMock(return_value=(False, None)),
            ),
            patch("kikubot.handlers.delivery.session_manager") as sm,
            patch(
                "kikubot.handlers.delivery.build_on_directive",
                return_value="[VOICE ON]",
            ),
        ):
            sm.consume_voice_directive = MagicMock(return_value="on")
            sm.send_to_window = AsyncMock(return_value=(True, "Sent"))
            status, _ = await deliver_user_text(1, 42, "@5", "привет")
            assert status == "sent"
            sent_text = sm.send_to_window.await_args.args[1]
            assert sent_text.startswith("[VOICE ON]")
            assert sent_text.endswith("привет")

    @pytest.mark.asyncio
    async def test_send_failure_reported(self):
        with (
            patch(
                "kikubot.handlers.delivery.try_route_to_text_option",
                new=AsyncMock(return_value=(False, None)),
            ),
            patch("kikubot.handlers.delivery.session_manager") as sm,
        ):
            sm.consume_voice_directive = MagicMock(return_value=None)
            sm.send_to_window = AsyncMock(return_value=(False, "Window not found"))
            status, detail = await deliver_user_text(1, 42, "@5", "привет")
            assert (status, detail) == ("error", "Window not found")


class TestWakeThenGuard:
    """A message to a stopped container agent wakes it and is delivered. The
    widget guard had read the DEAD pane; a resumed big session can open on
    the resume dialog, whose preselect a blind Enter takes."""

    @pytest.mark.asyncio
    async def test_widget_on_the_woken_pane_blocks_the_send(self):
        route = AsyncMock(
            side_effect=[(False, None), (False, "blocking_widget:ResumePrompt")]
        )
        with (
            patch("kikubot.handlers.delivery.try_route_to_text_option", new=route),
            patch("kikubot.handlers.delivery.session_manager") as sm,
            patch("kikubot.handlers.delivery.config") as cfg,
            patch(
                "kikubot.handlers.agent_restart.wake_docker_agent",
                new=AsyncMock(return_value=True),
            ),
        ):
            cfg.auto_resume_agents = True
            sm.consume_voice_directive = MagicMock(return_value=None)
            sm.send_to_window = AsyncMock(return_value=(False, "no session"))
            status, detail = await deliver_user_text(1, 42, "docker:a", "привет")
        assert (status, detail) == ("blocked_widget", "ResumePrompt")
        assert sm.send_to_window.await_count == 1  # never typed into the dialog


class TestForwardPendingText:
    """The topic's stashed first message goes through the same guard as every
    other message. It didn't use to: the bare send_to_window typed it — plus
    Enter — into whatever the freshly launched agent had on screen, and on a
    resumed session that screen is Claude Code's resume-cost dialog, whose
    preselected option compacts the conversation away."""

    @pytest.mark.asyncio
    async def test_clean_pane_delivers_immediately(self):
        bot = MagicMock()
        with (
            patch(
                "kikubot.handlers.delivery.deliver_user_text",
                new=AsyncMock(return_value=("sent", "")),
            ) as deliver,
            patch(
                "kikubot.handlers.delivery.handle_interactive_ui", new=AsyncMock()
            ) as surface,
        ):
            status = await forward_pending_text(bot, 1, 42, "@5", "привет")
            assert status == "sent"
            deliver.assert_awaited_once()
            surface.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_widget_on_screen_holds_the_message_back(self):
        bot = MagicMock()
        with (
            patch(
                "kikubot.handlers.delivery.deliver_user_text",
                new=AsyncMock(return_value=("held", "ResumePrompt")),
            ) as deliver,
            patch(
                "kikubot.handlers.delivery.handle_interactive_ui", new=AsyncMock()
            ) as surface,
            patch("kikubot.handlers.delivery.safe_send", new=AsyncMock()) as notify,
            patch("kikubot.handlers.delivery.session_manager") as sm,
        ):
            sm.resolve_chat_id = MagicMock(return_value=-100)
            status = await forward_pending_text(bot, 1, 42, "@5", "привет")
            assert status == "held"
            assert deliver.await_args.kwargs["bot"] is bot  # held, not bounced
            surface.assert_awaited_once()
            assert notify.await_args.args[2] == tr("bot.held_for_dialog")


@pytest.fixture
def clean_line():
    """No held message or flush task leaks from one test into another."""
    delivery._held.clear()
    yield
    for task in list(delivery._flush_tasks):
        task.cancel()
    delivery._held.clear()


def _widget_named(name: str | None):
    return None if name is None else SimpleNamespace(name=name)


def _screen(panes: list[str | None]):
    """session_manager mock whose pane shows ``panes`` in turn (the last one
    stays). A pane is a widget name, or None for the bare prompt."""
    sm = MagicMock()
    seq = list(panes)

    async def capture(_wid):
        return seq.pop(0) if len(seq) > 1 else seq[0]

    sm.capture_pane = AsyncMock(side_effect=capture)
    sm.send_to_window = AsyncMock(return_value=(True, ""))
    sm.consume_voice_directive = MagicMock(return_value=None)
    sm.is_reaction_ack_enabled = MagicMock(return_value=False)
    sm.resolve_binding = MagicMock(return_value=("tmux", "@5"))
    sm.resolve_chat_id = MagicMock(return_value=-100)
    return sm


class TestHeldBehindADialog:
    """A message sent while a dialog is on screen waits for the answer and then
    reaches the agent — it used to be bounced with «send it again», so every
    message and file sent during a permission prompt was lost."""

    async def _run(self, sm, *texts: str, route=None):
        route = route or AsyncMock(
            return_value=(False, "blocking_widget:PermissionPrompt")
        )
        with (
            patch("kikubot.handlers.delivery.session_manager", sm),
            patch("kikubot.handlers.delivery.try_route_to_text_option", new=route),
            patch(
                "kikubot.handlers.delivery.extract_interactive_content",
                side_effect=_widget_named,
            ),
            patch("kikubot.handlers.delivery.HELD_POLL_SEC", 0),
            patch("kikubot.handlers.delivery.safe_send", new=AsyncMock()) as notify,
        ):
            results = [
                await deliver_user_text(1, 42, "@5", t, bot=MagicMock()) for t in texts
            ]
            for _ in range(50):
                if "@5" not in delivery._held:
                    break
                await asyncio.sleep(0)
        return results, notify

    async def test_held_then_delivered_in_order_once_answered(self, clean_line):
        sm = _screen(["PermissionPrompt", "PermissionPrompt", None])
        results, _ = await self._run(sm, "first", "second")
        # The first opens the wait and names the dialog; the second just joins.
        assert results == [("held", "PermissionPrompt"), ("held", "")]
        sent = [c.args[1] for c in sm.send_to_window.await_args_list]
        assert sent == ["first", "second"]
        assert "@5" not in delivery._held

    async def test_a_later_message_never_overtakes_a_held_one(self, clean_line):
        """The dialog is gone by the second message, but the first still
        waits for the flush: typing the second now would reverse them."""
        sm = _screen(["PermissionPrompt", None])
        delivery._held["@5"] = [delivery._HeldMessage(1, 42, "first", None, None)]
        with (
            patch("kikubot.handlers.delivery.session_manager", sm),
            patch(
                "kikubot.handlers.delivery.extract_interactive_content",
                side_effect=_widget_named,
            ),
            patch("kikubot.handlers.delivery.try_route_to_text_option") as route,
        ):
            status = await deliver_user_text(1, 42, "@5", "second", bot=MagicMock())
        assert status == ("held", "")
        route.assert_not_called()
        sm.send_to_window.assert_not_awaited()
        assert [m.text for m in delivery._held["@5"]] == ["first", "second"]

    async def test_a_question_on_screen_still_takes_its_answer(self, clean_line):
        sm = _screen(["AskUserQuestion"])
        delivery._held["@5"] = [delivery._HeldMessage(1, 42, "first", None, None)]
        with (
            patch("kikubot.handlers.delivery.session_manager", sm),
            patch(
                "kikubot.handlers.delivery.extract_interactive_content",
                side_effect=_widget_named,
            ),
            patch(
                "kikubot.handlers.delivery.try_route_to_text_option",
                new=AsyncMock(return_value=(True, None)),
            ),
        ):
            status = await deliver_user_text(1, 42, "@5", "my answer", bot=MagicMock())
        assert status == ("routed", "")
        assert [m.text for m in delivery._held["@5"]] == ["first"]

    async def test_flush_waits_while_a_new_dialog_follows(self, clean_line):
        """Answering one prompt can bring the next: the held message must not
        be typed into that one."""
        sm = _screen(["PermissionPrompt", "PermissionPrompt", None])
        route = AsyncMock(return_value=(False, "blocking_widget:PermissionPrompt"))
        results, _ = await self._run(sm, "first", route=route)
        assert results == [("held", "PermissionPrompt")]
        assert sm.capture_pane.await_count >= 3
        assert [c.args[1] for c in sm.send_to_window.await_args_list] == ["first"]

    async def test_question_without_a_text_field_holds_too(self, clean_line):
        sm = _screen([None])
        route = AsyncMock(return_value=(False, "no_text_option"))
        results, _ = await self._run(sm, "first", route=route)
        assert results == [("held", "no_text_option")]
        assert held_note("no_text_option") == tr("bot.held_no_text_option")

    async def test_recorded_question_refusing_the_text_is_not_held(self, clean_line):
        sm = _screen([None])
        route = AsyncMock(return_value=(False, "blocking_widget:ask:not_an_option"))
        results, _ = await self._run(sm, "first", route=route)
        assert results == [("blocked_widget", "ask:not_an_option")]
        assert "@5" not in delivery._held

    async def test_without_a_bot_the_old_bounce_stays(self, clean_line):
        """The poll buttons' tap says «not sent» itself: nothing is held."""
        sm = _screen(["PermissionPrompt"])
        with (
            patch("kikubot.handlers.delivery.session_manager", sm),
            patch(
                "kikubot.handlers.delivery.try_route_to_text_option",
                new=AsyncMock(return_value=(False, "blocking_widget:PermissionPrompt")),
            ),
        ):
            status = await deliver_user_text(1, 42, "@5", "hi")
        assert status == ("blocked_widget", "PermissionPrompt")
        assert "@5" not in delivery._held

    async def test_gives_up_after_the_wait_and_says_so_once(self, clean_line):
        sm = _screen(["PermissionPrompt"])
        with patch("kikubot.handlers.delivery.HELD_WAIT_SEC", 0):
            results, notify = await self._run(sm, "first", "second")
        assert len(results) == 2
        sm.send_to_window.assert_not_awaited()
        notify.assert_awaited_once()
        assert notify.await_args.args[2] == tr("bot.held_undelivered", n=2)

    async def test_dropped_when_the_topic_was_rebound(self, clean_line):
        """An hour is long enough for the topic to point somewhere else.
        Delivering to the remembered window would hand the user's message to
        a different agent."""
        sm = _screen(["PermissionPrompt", None])
        sm.resolve_binding = MagicMock(return_value=("docker", "assistant"))
        await self._run(sm, "first")
        sm.send_to_window.assert_not_awaited()
        assert "@5" not in delivery._held


class TestWakeOnMessage:
    """A message to a stopped container agent wakes it and is then delivered."""

    async def _deliver(self, *, woke: bool, auto_resume: bool = True):
        from kikubot.handlers import agent_restart, delivery

        send = AsyncMock(
            side_effect=[(False, "Failed to send keys (docker)"), (True, "")]
        )
        wake = AsyncMock(return_value=woke)
        with (
            patch(
                "kikubot.handlers.delivery.try_route_to_text_option",
                new=AsyncMock(return_value=(False, None)),
            ),
            patch("kikubot.handlers.delivery.session_manager") as sm,
            patch.object(delivery.config, "auto_resume_agents", auto_resume),
            patch.object(agent_restart, "wake_docker_agent", wake),
        ):
            sm.send_to_window = send
            sm.consume_voice_directive.return_value = None
            sm.is_reaction_ack_enabled.return_value = False
            status, _ = await deliver_user_text(1, 42, "docker:agent/side", "hi")
        return status, send, wake

    async def test_woken_agent_gets_the_message(self):
        status, send, _ = await self._deliver(woke=True)
        assert status == "sent"
        assert send.await_count == 2

    async def test_agent_that_cannot_wake_reports_the_error(self):
        status, send, _ = await self._deliver(woke=False)
        assert status == "error"
        assert send.await_count == 1

    async def test_off_without_auto_resume(self):
        status, _, wake = await self._deliver(woke=True, auto_resume=False)
        assert status == "error"
        wake.assert_not_awaited()
