"""Tests for inbound media: file names, which handler each message kind
reaches, the text an agent gets for it, and the handlers' answers.

Telegram's ``document.file_name`` is client-supplied — a malicious
client could set it to ``"../../.credentials.json"``. For docker
bindings the saved path lives under the agent's bind-mounted
workspace, so a traversal would land on host paths the container
could otherwise never touch.
"""

from __future__ import annotations

import pytest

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
                MagicMock(), update, 1, 42, "@5", "(image attached: /x.jpg)"
            )
        assert status == "blocked"
        reply.assert_awaited_once()

    async def test_held_file_says_so_once_and_sends_no_ack(self) -> None:
        """A file sent during a dialog waits for it (delivery holds it): the
        first one tells the user why, the ones after it stay quiet."""
        from unittest.mock import AsyncMock, MagicMock, patch

        from kikubot.handlers.media import _deliver_media_text
        from kikubot.i18n import tr

        bot = MagicMock()
        for detail, notes in (("PermissionPrompt", 1), ("", 0)):
            with (
                patch(
                    "kikubot.handlers.media.deliver_user_text",
                    new=AsyncMock(return_value=("held", detail)),
                ) as deliver,
                patch("kikubot.handlers.media.safe_reply", new=AsyncMock()) as reply,
            ):
                status, _ = await _deliver_media_text(
                    bot, MagicMock(), 1, 42, "@5", "(image attached: /x.jpg)"
                )
            assert status == "blocked"  # no «sent» ack: it isn't, yet
            assert deliver.await_args.kwargs["bot"] is bot
            assert reply.await_count == notes
            if notes:
                assert reply.await_args.args[1] == tr("bot.held_for_dialog")

    async def test_sent_and_routed_count_as_ok(self) -> None:
        from unittest.mock import AsyncMock, MagicMock, patch

        from kikubot.handlers.media import _deliver_media_text

        for outcome in ("sent", "routed"):
            update = MagicMock()
            with patch(
                "kikubot.handlers.media.deliver_user_text",
                new=AsyncMock(return_value=(outcome, "")),
            ):
                status, _ = await _deliver_media_text(
                    MagicMock(), update, 1, 42, "@5", "x"
                )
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

        from kikubot.handlers.media import _FIELD_MAX, location_text

        loc = Location(longitude=2.0, latitude=1.0)
        text = location_text(loc, Venue(loc, "x" * 1000, ""))
        assert "x" * _FIELD_MAX not in text
        assert "x" * (_FIELD_MAX - 1) + "…" in text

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
        kwargs = deliver.await_args.kwargs
        assert (kwargs["ack_chat_id"], kwargs["ack_message_id"]) == (-100, 9)
        assert kwargs["bot"] is not None  # a dialog holds it, doesn't bounce it
        assert reply.await_args.args[1] == tr("media.location_sent")
        refresh.assert_not_awaited()
        failure.assert_not_awaited()

    async def test_routed_into_a_question_refreshes_it(self) -> None:
        _, reply, refresh, _ = await self._run("routed")
        refresh.assert_awaited_once()
        reply.assert_awaited_once()

    async def test_held_says_why_it_waits(self) -> None:
        from kikubot.i18n import tr

        _, reply, _, failure = await self._run("held")
        assert reply.await_args.args[1] == tr("bot.held_for_dialog")
        failure.assert_not_awaited()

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


# ── every kind of message reaches a handler that forwards it ─────────────────


def _message(**kind):
    from datetime import datetime, timezone

    from telegram import Chat, Message

    return Message(1, datetime.now(timezone.utc), Chat(-100, "supergroup"), **kind)


def _first_handler(update) -> str:
    """The callback PTB runs for ``update``: the first match in group 0."""
    from kikubot.bot import create_bot

    for handler in create_bot().handlers[0]:
        if handler.check_update(update):
            return handler.callback.__name__
    return ""


def _poll(question: str, options: list[str], kind="regular", multiple=False):
    from telegram import Poll, PollOption

    return Poll(
        "1",
        question,
        [PollOption(o, 0, persistent_id=o) for o in options],
        0,
        False,
        True,
        kind,
        multiple,
        allows_revoting=False,
        members_only=False,
    )


def _kinds():
    from telegram import (
        Animation,
        Audio,
        Chat,
        Checklist,
        ChecklistTask,
        Contact,
        Dice,
        Document,
        Sticker,
        Story,
    )

    return [
        (
            "audio",
            {"audio": Audio("a", "ua", 60, file_name="x.m4a", mime_type="audio/mp4")},
            "document_handler",
        ),
        (
            "gif",  # Telegram sets document beside animation
            {
                "animation": Animation("g", "ug", 1, 1, 1),
                "document": Document("g", "ug", mime_type="video/mp4"),
            },
            "document_handler",
        ),
        (
            "sticker",
            {"sticker": Sticker("s", "us", 512, 512, False, False, "regular")},
            "shared_item_handler",
        ),
        ("contact", {"contact": Contact("+15550100", "Ann")}, "shared_item_handler"),
        (
            "poll",
            {"poll": _poll("Q?", ["A"])},
            "shared_item_handler",
        ),
        (
            "checklist",
            {"checklist": Checklist("T", [ChecklistTask(1, "a")])},
            "shared_item_handler",
        ),
        ("dice", {"dice": Dice(4, "🎲")}, "shared_item_handler"),
        (
            "story",  # the bot can't open a story: the honest answer stays
            {"story": Story(Chat(1, "private"), 5)},
            "unsupported_content_handler",
        ),
    ]


@pytest.mark.parametrize(
    "name, kind, expected", _kinds(), ids=lambda v: v if isinstance(v, str) else ""
)
def test_message_kind_reaches_its_handler(name: str, kind: dict, expected: str) -> None:
    assert _first_handler(_update_of(_message(**kind))) == expected


# ── the text an agent gets ───────────────────────────────────────────────────


class TestItemText:
    def test_contact(self) -> None:
        from telegram import Contact

        from kikubot.handlers.media import contact_text

        assert contact_text(Contact("+15550100", "Ann", "Lee")) == (
            "(contact shared: Ann Lee — +15550100)"
        )

    def test_poll_and_quiz(self) -> None:
        from kikubot.handlers.media import poll_text

        poll = _poll("Where\nto eat?", ["Cafe", "Home"], multiple=True)
        assert poll_text(poll) == (
            "(poll shared: Where to eat? — options: Cafe; Home; "
            "several answers allowed)"
        )
        quiz = _poll("2+2?", ["3", "4"], kind="quiz")
        assert poll_text(quiz).startswith("(quiz shared: 2+2? — options:")

    def test_checklist_marks_done_tasks(self) -> None:
        from telegram import Checklist

        from kikubot.handlers.media import checklist_text

        # As Telegram sends it: an open task's completion_date is 0.
        checklist = Checklist.de_json(
            {
                "title": "Trip",
                "tasks": [
                    {"id": 1, "text": "Tickets", "completion_date": 0},
                    {
                        "id": 2,
                        "text": "Visa",
                        "completion_date": 1767225600,
                        "completed_by_user": {
                            "id": 7,
                            "is_bot": False,
                            "first_name": "A",
                        },
                    },
                ],
            },
            None,
        )
        assert checklist_text(checklist) == (
            "(checklist shared: Trip)\n- [ ] Tickets\n- [x] Visa"
        )

    def test_dice(self) -> None:
        from telegram import Dice

        from kikubot.handlers.media import dice_text

        assert dice_text(Dice(4, "🎲")) == "(dice sent: 🎲 — it landed on 4)"

    def test_sticker(self) -> None:
        from telegram import Sticker

        from kikubot.handlers.media import sticker_text

        s = Sticker("s", "us", 512, 512, False, False, "regular", emoji="😀")
        assert sticker_text(s, "/w/.inbox/1_s.webp") == (
            "(sticker sent: 😀 — image attached: /w/.inbox/1_s.webp)"
        )
        assert sticker_text(s, None) == "(sticker sent: 😀)"
        bare = Sticker("s", "us", 512, 512, False, False, "regular")
        assert sticker_text(bare, None) == "(sticker sent)"

    def test_every_item_reads_as_plumbing_for_picker_titles(self) -> None:
        from telegram import Contact, Dice, Sticker

        from kikubot.handlers import media
        from kikubot.session import _is_machine_user_text

        texts = [
            media.contact_text(Contact("+1", "A")),
            media.poll_text(_poll("Q", ["A"], kind="quiz")),
            media.dice_text(Dice(1, "🎯")),
            media.sticker_text(Sticker("s", "us", 1, 1, False, False, "regular"), None),
        ]
        assert all(_is_machine_user_text(t) for t in texts), texts


class TestStickerImage:
    """A still sticker goes over as itself, an animated one as its preview."""

    async def _run(self, sticker, tmp_path):
        from unittest.mock import patch

        from kikubot.handlers import media

        with (
            patch.object(media, "_IMAGES_DIR", tmp_path),
            patch.object(media, "session_manager") as sm,
        ):
            sm._is_docker_binding.return_value = False
            return await media._sticker_image(sticker, "@5")

    def _file(self, path: str):
        from unittest.mock import AsyncMock, MagicMock

        tg_file = MagicMock(file_path=path)
        tg_file.download_to_drive = AsyncMock()
        return tg_file

    async def test_still_sticker_is_its_own_picture(self, tmp_path) -> None:
        from unittest.mock import AsyncMock, MagicMock

        sticker = MagicMock(is_animated=False, is_video=False, file_unique_id="S1")
        sticker.get_file = AsyncMock(return_value=self._file("stickers/f.webp"))
        marker = await self._run(sticker, tmp_path)
        assert marker is not None and marker.endswith("_sticker_S1.webp")

    async def test_animated_sticker_sends_its_preview(self, tmp_path) -> None:
        from unittest.mock import AsyncMock, MagicMock

        thumb = MagicMock(file_unique_id="T1")
        thumb.get_file = AsyncMock(return_value=self._file("thumbnails/f.jpg"))
        sticker = MagicMock(is_animated=True, is_video=False, thumbnail=thumb)
        marker = await self._run(sticker, tmp_path)
        assert marker is not None and marker.endswith("_sticker_T1.jpg")
        sticker.get_file.assert_not_called()

    async def test_no_preview_or_failed_download_is_no_picture(self, tmp_path) -> None:
        from unittest.mock import AsyncMock, MagicMock

        from telegram.error import TelegramError

        no_thumb = MagicMock(is_animated=False, is_video=True, thumbnail=None)
        assert await self._run(no_thumb, tmp_path) is None
        failing = MagicMock(is_animated=False, is_video=False)
        failing.get_file = AsyncMock(side_effect=TelegramError("gone"))
        assert await self._run(failing, tmp_path) is None


class TestSharedItemHandler:
    async def _run(self, outcome: str, **kind):
        from unittest.mock import AsyncMock, MagicMock, patch

        from kikubot.handlers import media

        update = MagicMock()
        for attr in ("sticker", "contact", "poll", "checklist", "dice"):
            setattr(update.message, attr, kind.get(attr))
        update.message.chat.type = "supergroup"
        update.message.chat.id = -100
        update.message.message_id = 9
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
                media, "_sticker_image", new=AsyncMock(return_value="/i/s.webp")
            ),
            patch.object(
                media, "deliver_user_text", new=AsyncMock(return_value=(outcome, "d"))
            ) as deliver,
            patch.object(media, "safe_reply", new=AsyncMock()) as reply,
            patch.object(media, "refresh_after_answer", new=AsyncMock()),
            patch.object(media, "report_delivery_failure", new=AsyncMock()) as failure,
        ):
            await media.shared_item_handler(update, MagicMock())
        return deliver, reply, failure

    async def test_contact_is_sent_and_confirmed(self) -> None:
        from telegram import Contact

        from kikubot.i18n import tr

        deliver, reply, failure = await self._run(
            "sent", contact=Contact("+15550100", "Ann")
        )
        assert deliver.await_args.args[3] == "(contact shared: Ann — +15550100)"
        assert reply.await_args.args[1] == tr("media.contact_sent")
        failure.assert_not_awaited()

    async def test_sticker_goes_with_its_picture(self) -> None:
        from telegram import Sticker

        deliver, _, _ = await self._run(
            "sent",
            sticker=Sticker("s", "us", 1, 1, False, False, "regular", emoji="👍"),
        )
        assert deliver.await_args.args[3] == (
            "(sticker sent: 👍 — image attached: /i/s.webp)"
        )

    async def test_blocked_says_send_again(self) -> None:
        from telegram import Dice

        from kikubot.i18n import tr

        _, reply, failure = await self._run("blocked_widget", dice=Dice(3, "🎲"))
        assert reply.await_args.args[1] == tr("media.item_blocked")
        failure.assert_not_awaited()

    async def test_failure_is_reported(self) -> None:
        from telegram import Dice

        _, reply, failure = await self._run("error", dice=Dice(3, "🎲"))
        failure.assert_awaited_once()
        reply.assert_not_awaited()


class TestAudioFile:
    """An .m4a/.mp3 Telegram shows with a player goes over as a file."""

    async def _run(self, audio, tmp_path):
        from unittest.mock import AsyncMock, MagicMock, patch

        from kikubot.handlers import media

        update = MagicMock()
        update.message.document = None
        update.message.audio = audio
        update.message.caption = None
        update.message.media_group_id = None
        update.message.chat.type = "supergroup"
        update.message.chat.send_action = AsyncMock()
        with (
            patch.object(media, "_FILES_DIR", tmp_path),
            patch.object(media, "effective_user", return_value=MagicMock(id=1)),
            patch.object(media, "is_user_allowed", return_value=True),
            patch.object(media, "get_thread_id", return_value=42),
            patch.object(media, "cancel_pending_naming"),
            patch.object(media, "session_manager") as sm,
            patch.object(
                media,
                "_validate_media_context",
                new=AsyncMock(return_value=("@5", None)),
            ),
            patch.object(
                media, "deliver_user_text", new=AsyncMock(return_value=("sent", ""))
            ) as deliver,
            patch.object(media, "safe_reply", new=AsyncMock()) as reply,
        ):
            sm._is_docker_binding.return_value = False
            await media.document_handler(update, MagicMock())
        return deliver, reply

    def _audio(self, **fields):
        from unittest.mock import AsyncMock, MagicMock

        tg_file = MagicMock()
        tg_file.download_to_drive = AsyncMock()
        audio = MagicMock(file_unique_id="UA", file_size=1000, **fields)
        audio.get_file = AsyncMock(return_value=tg_file)
        return audio

    async def test_named_audio_keeps_its_name(self, tmp_path) -> None:
        from kikubot.i18n import tr

        audio = self._audio(file_name="Visit.m4a", mime_type="audio/mp4")
        deliver, reply = await self._run(audio, tmp_path)
        text = deliver.await_args.args[3]
        assert text.startswith(f"(file attached: {tmp_path}/")
        assert text.endswith("_Visit.m4a)")
        assert reply.await_args.args[1] == tr("media.file_sent", name="Visit.m4a")

    async def test_nameless_audio_keeps_its_type(self, tmp_path) -> None:
        audio = self._audio(file_name=None, mime_type="audio/mpeg")
        deliver, _ = await self._run(audio, tmp_path)
        assert deliver.await_args.args[3].endswith("_file_UA.mp3)")

    async def test_over_20_mb_is_refused_before_download(self, tmp_path) -> None:
        from kikubot.i18n import tr

        audio = self._audio(file_name="Visit.m4a", mime_type="audio/mp4")
        audio.file_size = 27_000_000
        deliver, reply = await self._run(audio, tmp_path)
        deliver.assert_not_awaited()
        audio.get_file.assert_not_awaited()
        assert reply.await_args.args[1] == tr("media.file_too_big", mb=26)
