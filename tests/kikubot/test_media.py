"""Tests for media inbound-filename sanitization.

Telegram's ``document.file_name`` is client-supplied — a malicious
client could set it to ``"../../.credentials.json"``. For docker
bindings the saved path lives under the agent's bind-mounted
workspace, so a traversal would land on host paths the container
could otherwise never touch.
"""

from __future__ import annotations

from kikubot.handlers.media import _safe_filename_component


class TestSafeFilenameComponent:
    def test_plain_name_passes(self) -> None:
        assert _safe_filename_component("report.pdf") == "report.pdf"

    def test_strips_unix_traversal(self) -> None:
        # Basename collapse should leave nothing usable.
        assert _safe_filename_component("../../.credentials.json") == ""

    def test_strips_windows_traversal(self) -> None:
        # Basename "secrets.txt" itself isn't malicious — the leading
        # ``..\\..\\`` just gets collapsed away. What matters is that
        # nothing escapes the inbox dir.
        assert _safe_filename_component("..\\..\\secrets.txt") == "secrets.txt"

    def test_strips_absolute_path(self) -> None:
        # Basename of "/etc/passwd" is "passwd" — no traversal, usable.
        assert _safe_filename_component("/etc/passwd") == "passwd"

    def test_rejects_dot_only(self) -> None:
        assert _safe_filename_component(".") == ""
        assert _safe_filename_component("..") == ""

    def test_rejects_leading_dot(self) -> None:
        # Keep the inbox dir free of hidden files that would slip past
        # casual listings.
        assert _safe_filename_component(".env") == ""
        assert _safe_filename_component(".credentials.json") == ""

    def test_rejects_empty(self) -> None:
        assert _safe_filename_component("") == ""

    def test_keeps_spaces_and_unicode(self) -> None:
        # These are legitimate user file names; no reason to reject.
        assert _safe_filename_component("мой отчёт.pdf") == "мой отчёт.pdf"

    def test_mixed_separator_then_basename(self) -> None:
        assert _safe_filename_component("a/b\\c.txt") == "c.txt"


class TestMediaWidgetGuard:
    """Photo/document markers must go through deliver_user_text: a raw
    send_to_window with an interactive widget open types the marker into
    the widget and presses Enter — on a permission prompt that GRANTS it."""

    async def test_blocked_widget_stops_delivery_and_tells_user(self) -> None:
        from unittest.mock import AsyncMock, MagicMock, patch

        from kikubot.handlers.media import _deliver_media_text

        update = MagicMock()
        update.message.chat.id = -100123
        update.message.message_id = 7

        with (
            patch(
                "kikubot.handlers.media.deliver_user_text",
                new=AsyncMock(return_value=("blocked_widget", "PermissionPrompt")),
            ),
            patch("kikubot.handlers.media.safe_reply", new=AsyncMock()) as reply,
        ):
            status, _ = await _deliver_media_text(
                update, 1, 42, "@5", "(image attached: /x.jpg)"
            )
        assert status == "blocked"
        reply.assert_awaited_once()

    async def test_sent_and_routed_count_as_ok(self) -> None:
        from unittest.mock import AsyncMock, MagicMock, patch

        from kikubot.handlers.media import _deliver_media_text

        for outcome in ("sent", "routed"):
            update = MagicMock()
            with patch(
                "kikubot.handlers.media.deliver_user_text",
                new=AsyncMock(return_value=(outcome, "")),
            ):
                status, _ = await _deliver_media_text(update, 1, 42, "@5", "x")
            assert status == "ok"


class TestLocationText:
    """A shared location reaches the agent as one line of coordinates."""

    def test_plain_location(self) -> None:
        from telegram import Location

        from kikubot.handlers.media import location_text

        assert location_text(Location(longitude=121.4737, latitude=31.2304)) == (
            "(location shared: 31.230400, 121.473700 — "
            "https://maps.google.com/?q=31.230400,121.473700)"
        )

    def test_accuracy_and_live(self) -> None:
        from telegram import Location

        from kikubot.handlers.media import location_text

        text = location_text(
            Location(
                longitude=-0.1,
                latitude=51.5,
                horizontal_accuracy=24.6,
                live_period=900,
            )
        )
        assert "51.500000, -0.100000 (±25 m)" in text
        assert text.endswith("; a live location, only its first point is forwarded)")

    def test_venue_leads_with_place_on_one_line(self) -> None:
        from telegram import Location, Venue

        from kikubot.handlers.media import location_text

        loc = Location(longitude=2.0, latitude=1.0)
        venue = Venue(loc, "Cafe\nOne​", "1 Main St\r\n\x1b[31mX")
        text = location_text(loc, venue)
        assert text.startswith("(location shared: Cafe One, 1 Main St [31mX — 1.0")
        assert "\n" not in text and "\x1b" not in text and "\r" not in text

    def test_venue_field_is_capped(self) -> None:
        from telegram import Location, Venue

        from kikubot.handlers.media import _PLACE_FIELD_MAX, location_text

        loc = Location(longitude=2.0, latitude=1.0)
        text = location_text(loc, Venue(loc, "x" * 1000, ""))
        assert "x" * _PLACE_FIELD_MAX not in text
        assert "x" * (_PLACE_FIELD_MAX - 1) + "…" in text

    def test_reads_as_plumbing_for_picker_titles(self) -> None:
        from telegram import Location

        from kikubot.handlers.media import location_text
        from kikubot.session import _is_machine_user_text

        assert _is_machine_user_text(location_text(Location(2.0, 1.0)))

    def test_venue_message_matches_the_location_filter(self) -> None:
        from datetime import datetime, timezone

        from telegram import Chat, Location, Message, Venue
        from telegram.ext import filters

        loc = Location(longitude=2.0, latitude=1.0)
        msg = Message(
            1,
            datetime.now(timezone.utc),
            Chat(-100, "supergroup"),
            location=loc,
            venue=Venue(loc, "Cafe", "1 Main St"),
        )
        assert filters.LOCATION.check_update(_update_of(msg))


def _update_of(message):
    from telegram import Update

    return Update(1, message=message)


class TestLocationHandler:
    """The handler delivers through deliver_user_text and answers per outcome."""

    async def _run(self, outcome: str):
        from unittest.mock import AsyncMock, MagicMock, patch

        from telegram import Location

        from kikubot.handlers import media

        update = MagicMock()
        update.message.location = Location(longitude=2.0, latitude=1.0)
        update.message.venue = None
        update.message.chat.type = "supergroup"
        update.message.chat.id = -100
        update.message.message_id = 9
        context = MagicMock()
        with (
            patch.object(media, "effective_user", return_value=MagicMock(id=1)),
            patch.object(media, "is_user_allowed", return_value=True),
            patch.object(media, "get_thread_id", return_value=42),
            patch.object(media, "cancel_pending_naming"),
            patch.object(media, "session_manager"),
            patch.object(
                media,
                "_validate_media_context",
                new=AsyncMock(return_value=("@5", None)),
            ),
            patch.object(
                media, "deliver_user_text", new=AsyncMock(return_value=(outcome, "d"))
            ) as deliver,
            patch.object(media, "safe_reply", new=AsyncMock()) as reply,
            patch.object(media, "refresh_after_answer", new=AsyncMock()) as refresh,
            patch.object(media, "report_delivery_failure", new=AsyncMock()) as failure,
        ):
            await media.location_handler(update, context)
        return deliver, reply, refresh, failure

    async def test_sent_is_confirmed(self) -> None:
        from kikubot.i18n import tr

        deliver, reply, refresh, failure = await self._run("sent")
        args = deliver.await_args.args
        assert args[:3] == (1, 42, "@5")
        assert args[3].startswith("(location shared: 1.000000, 2.000000")
        assert deliver.await_args.kwargs == {"ack_chat_id": -100, "ack_message_id": 9}
        assert reply.await_args.args[1] == tr("media.location_sent")
        refresh.assert_not_awaited()
        failure.assert_not_awaited()

    async def test_routed_into_a_question_refreshes_it(self) -> None:
        _, reply, refresh, _ = await self._run("routed")
        refresh.assert_awaited_once()
        reply.assert_awaited_once()

    async def test_blocked_says_send_again(self) -> None:
        from kikubot.i18n import tr

        for outcome in ("blocked_widget", "blocked_no_text_option"):
            _, reply, _, failure = await self._run(outcome)
            assert reply.await_args.args[1] == tr("media.location_blocked")
            failure.assert_not_awaited()

    async def test_failure_is_reported(self) -> None:
        _, reply, _, failure = await self._run("error")
        failure.assert_awaited_once()
        reply.assert_not_awaited()
