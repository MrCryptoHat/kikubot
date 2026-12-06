"""Tests for handlers.inbound_order: a topic's messages reach the agent in the
order they were sent, however long each one's pre-delivery work takes."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import pytest
from telegram import Update

from kikubot.handlers import album, coalesce, inbound_order
from kikubot.handlers.inbound_order import in_line, wait_turn


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    inbound_order.reset_for_tests()
    monkeypatch.setattr(album, "QUIET_SEC", 0.05)
    monkeypatch.setattr(album, "_albums", {})
    monkeypatch.setattr(coalesce, "FLUSH_TIMEOUT", 0.05)
    monkeypatch.setattr(coalesce, "_buffers", {})
    monkeypatch.setattr(coalesce, "_locks", {})
    yield
    inbound_order.reset_for_tests()


def _update(thread: int = 7, chat: int = -100, mid: int = 1) -> MagicMock:
    upd = MagicMock(spec=Update)
    upd.message.message_thread_id = thread
    upd.message.message_id = mid
    upd.effective_chat.id = chat
    return upd


def _handler(log: list[str], name: str, work: float):
    """A message handler: ``work`` seconds of download/transcription, then
    the delivery, which is what must come out in order."""

    @in_line
    async def handle(update) -> None:
        await asyncio.sleep(work)
        await wait_turn()
        log.append(name)

    return handle


async def _start(*coros) -> None:
    """Start handlers the way PTB does: one task each, in update order."""
    await asyncio.gather(*(asyncio.create_task(c) for c in coros))


# ── the bug: a later, quicker message overtook an earlier, slower one ────────


async def test_a_text_waits_for_the_voice_note_sent_before_it() -> None:
    log: list[str] = []
    voice = _handler(log, "voice", 0.15)  # transcribing
    text = _handler(log, "text", 0.0)
    await _start(voice(_update(mid=1)), text(_update(mid=2)))
    assert log == ["voice", "text"]


async def test_a_short_voice_note_waits_for_the_long_one_before_it() -> None:
    log: list[str] = []
    long_v = _handler(log, "long", 0.2)
    short_v = _handler(log, "short", 0.02)
    third = _handler(log, "third", 0.1)
    await _start(long_v(_update(mid=1)), short_v(_update(mid=2)), third(_update(mid=3)))
    assert log == ["long", "short", "third"]


async def test_the_slow_work_still_runs_in_parallel() -> None:
    log: list[str] = []
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await _start(*(_handler(log, f"m{i}", 0.1)(_update(mid=i)) for i in range(5)))
    assert log == [f"m{i}" for i in range(5)]
    assert loop.time() - t0 < 0.3  # not 5 × 0.1 one after another


async def test_other_topics_do_not_wait() -> None:
    log: list[str] = []
    slow = _handler(log, "slow-topic-A", 0.15)
    fast = _handler(log, "fast-topic-B", 0.0)
    await _start(slow(_update(thread=1)), fast(_update(thread=2)))
    assert log == ["fast-topic-B", "slow-topic-A"]


async def test_a_handler_that_gives_up_frees_its_place() -> None:
    log: list[str] = []

    @in_line
    async def fails(update) -> None:
        await asyncio.sleep(0.05)
        raise RuntimeError("download failed")

    text = _handler(log, "text", 0.0)
    results = await asyncio.gather(
        asyncio.create_task(fails(_update(mid=1))),
        asyncio.create_task(text(_update(mid=2))),
        return_exceptions=True,
    )
    assert isinstance(results[0], RuntimeError)
    assert log == ["text"]


async def test_a_stuck_message_delays_the_next_once_not_for_good(
    monkeypatch, caplog
) -> None:
    monkeypatch.setattr(inbound_order, "WAIT_CAP_SEC", 0.1)
    stuck = inbound_order.take((-100, 7))  # never released
    log: list[str] = []
    second = _handler(log, "second", 0.0)
    third = _handler(log, "third", 0.0)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await second(_update(mid=2))
    assert loop.time() - t0 >= 0.1
    assert "still pending" in caplog.text
    t1 = loop.time()
    await third(_update(mid=3))
    assert loop.time() - t1 < 0.05  # the line healed past the stuck one
    assert log == ["second", "third"]
    stuck.release()


async def test_nested_decorated_handlers_keep_one_place() -> None:
    # The rich-message handler calls the text handler: a second place would
    # wait behind the first, held by the very call waiting — a deadlock.
    log: list[str] = []
    inner = _handler(log, "inner", 0.0)

    @in_line
    async def outer(update) -> None:
        await inner(update)

    await asyncio.wait_for(outer(_update()), 1.0)
    assert log == ["inner"]


async def test_wait_turn_outside_a_handler_does_not_wait() -> None:
    inbound_order.take((-100, 7))  # someone's place, never released
    await asyncio.wait_for(wait_turn(), 0.5)


# ── buffers: an album and a split paste go out in their first item's place ──


async def test_a_text_after_an_album_waits_for_the_album() -> None:
    log: list[str] = []
    key = (1, 7, "grp")

    async def deliver(text, first, count) -> None:
        await wait_turn()
        log.append(f"album:{count}")

    def item(mid: int, download: float):
        @in_line
        async def handle(update) -> None:
            album.open_item(key, mid)
            await asyncio.sleep(download)
            album.close_item(
                key,
                mid,
                update=update,
                caption="",
                attach=f"(image attached: /p/{mid}.jpg)",
                deliver=deliver,
            )

        return handle

    text = _handler(log, "text", 0.0)
    await _start(
        item(1, 0.05)(_update(mid=1)),
        item(2, 0.02)(_update(mid=2)),
        text(_update(mid=3)),
    )
    await asyncio.sleep(0.2)
    assert log == ["album:2", "text"]


async def test_a_split_paste_goes_out_in_place_without_deadlock() -> None:
    log: list[str] = []
    big = "x" * coalesce.NEAR_CEILING

    def fragment(text: str):
        @in_line
        async def handle(update) -> None:
            async def flush(full: str) -> None:
                await wait_turn()
                log.append(f"paste:{len(full)}")

            await coalesce.coalesce_text(1, 7, update.message.message_id, text, flush)

        return handle

    voice = _handler(log, "voice", 0.1)  # sent before the paste
    after = _handler(log, "after", 0.0)  # sent after it
    await asyncio.wait_for(
        _start(
            voice(_update(mid=1)),
            fragment(big)(_update(mid=2)),
            fragment("tail")(_update(mid=3)),
            after(_update(mid=4)),
        ),
        2.0,
    )
    assert log == ["voice", f"paste:{len(big) + 4}", "after"]


async def test_a_full_width_paste_flushed_by_the_timer_keeps_its_place() -> None:
    log: list[str] = []
    big = "y" * coalesce.NEAR_CEILING

    @in_line
    async def fragment(update) -> None:
        async def flush(full: str) -> None:
            await wait_turn()
            log.append("paste")

        await coalesce.coalesce_text(1, 7, update.message.message_id, big, flush)

    voice_after = _handler(log, "voice-after", 0.0)
    await _start(fragment(_update(mid=1)), voice_after(_update(mid=2)))
    await asyncio.sleep(0.2)
    assert log == ["paste", "voice-after"]


# ── the real seams ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "module, name",
    [
        ("kikubot.bot", "text_handler"),
        ("kikubot.handlers.media", "photo_handler"),
        ("kikubot.handlers.media", "document_handler"),
        ("kikubot.handlers.media", "voice_handler"),
        ("kikubot.handlers.media", "video_handler"),
        ("kikubot.handlers.media", "location_handler"),
        ("kikubot.handlers.media", "shared_item_handler"),
    ],
)
def test_every_message_handler_stands_in_line(module: str, name: str) -> None:
    import importlib

    handler = getattr(importlib.import_module(module), name)
    assert getattr(handler, "__wrapped__", None) is not None, (
        f"{name} must be decorated with inbound_order.in_line"
    )


async def test_deliver_user_text_writes_only_after_the_earlier_message() -> None:
    from unittest.mock import AsyncMock, patch

    from kikubot.handlers.delivery import deliver_user_text

    log: list[str] = []

    async def send(wid, text):
        log.append(text)
        return True, "Sent"

    @in_line
    async def voice(update) -> None:
        await asyncio.sleep(0.15)  # transcription
        await deliver_user_text(1, 7, "@5", "voice")

    @in_line
    async def text(update) -> None:
        await deliver_user_text(1, 7, "@5", "text")

    with (
        patch(
            "kikubot.handlers.delivery.try_route_to_text_option",
            new=AsyncMock(return_value=(False, None)),
        ),
        patch("kikubot.handlers.delivery.session_manager") as sm,
    ):
        sm.consume_voice_directive = MagicMock(return_value=None)
        sm.send_to_window = AsyncMock(side_effect=send)
        await _start(voice(_update(mid=1)), text(_update(mid=2)))
    assert log == ["voice", "text"]
