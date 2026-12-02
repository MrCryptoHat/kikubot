"""The agent's `(send file: …)` / `(send photo: …)` markers.

A file marker uploads a document; a photo marker shows the image inline, as
an album when several come in a row, and falls back to a document whenever
Telegram wouldn't take it as a photo. Rejected and missing paths are reported
in-topic, never dropped silently.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from kikubot.handlers import send_markers


class _Calls:
    """Records the order of sends across the patched helpers."""

    def __init__(self, photo_result: Any = object()) -> None:
        self.log: list[tuple[str, Any]] = []
        self.photo_result = photo_result

    async def photo(self, _bot, _chat, images, **kw):
        self.log.append(("photo", len(images), kw.get("message_thread_id")))
        return self.photo_result

    async def document(self, _bot, _chat, path, **kw):
        self.log.append(("document", Path(path).name))
        return object()

    async def notice(self, _bot, _chat, text, **kw):
        self.log.append(("notice", text))
        return object()


async def _deliver(tmp_path: Path, text: str, calls: _Calls) -> str:
    def resolve(_wid: str, raw: str) -> Path | None:
        return None if raw.startswith("/auth/") else Path(raw)

    with (
        patch.object(
            send_markers.session_manager, "resolve_agent_file_path", side_effect=resolve
        ),
        patch.object(send_markers, "send_photo", new=calls.photo),
        patch.object(send_markers, "send_document", new=calls.document),
        patch.object(send_markers, "safe_send", new=calls.notice),
    ):
        return await send_markers.deliver_markers(
            AsyncMock(), -100, "@5", text, message_thread_id=42
        )


def _img(tmp_path: Path, name: str, size: int = 10) -> Path:
    p = tmp_path / name
    p.write_bytes(b"x" * size)
    return p


class TestDeliverMarkers:
    async def test_file_marker_sends_a_document(self, tmp_path: Path) -> None:
        f = _img(tmp_path, "a.png")
        calls = _Calls()
        rest = await _deliver(tmp_path, f"Here it is\n(send file: {f})\nbye", calls)
        assert calls.log == [("document", "a.png")]
        assert rest == "Here it is\nbye"

    async def test_photo_marker_sends_a_photo(self, tmp_path: Path) -> None:
        f = _img(tmp_path, "a.JPG")
        calls = _Calls()
        rest = await _deliver(tmp_path, f"(send photo: {f})", calls)
        assert calls.log == [("photo", 1, 42)]
        assert rest == ""

    async def test_consecutive_photos_make_one_album(self, tmp_path: Path) -> None:
        a, b = _img(tmp_path, "a.png"), _img(tmp_path, "b.webp")
        calls = _Calls()
        await _deliver(tmp_path, f"(send photo: {a})\n(send photo: {b})", calls)
        assert calls.log == [("photo", 2, 42)]

    async def test_album_is_capped_at_ten(self, tmp_path: Path) -> None:
        paths = [_img(tmp_path, f"{i}.png") for i in range(12)]
        calls = _Calls()
        await _deliver(tmp_path, "".join(f"(send photo: {p})" for p in paths), calls)
        assert calls.log == [("photo", 10, 42), ("photo", 2, 42)]

    async def test_order_is_kept_across_kinds(self, tmp_path: Path) -> None:
        a, d, b = (
            _img(tmp_path, "a.png"),
            _img(tmp_path, "r.pdf"),
            _img(tmp_path, "b.png"),
        )
        calls = _Calls()
        await _deliver(
            tmp_path, f"(send photo: {a})(send file: {d})(send photo: {b})", calls
        )
        assert calls.log == [("photo", 1, 42), ("document", "r.pdf"), ("photo", 1, 42)]

    @pytest.mark.parametrize("name,size", [("a.gif", 10), ("a.pdf", 10)])
    async def test_not_a_photo_type_goes_as_document(
        self, tmp_path: Path, name: str, size: int
    ) -> None:
        f = _img(tmp_path, name, size)
        calls = _Calls()
        await _deliver(tmp_path, f"(send photo: {f})", calls)
        assert calls.log == [("document", name)]

    async def test_photo_over_ten_mb_goes_as_document(self, tmp_path: Path) -> None:
        f = _img(tmp_path, "big.png", send_markers.PHOTO_MAX_BYTES + 1)
        calls = _Calls()
        await _deliver(tmp_path, f"(send photo: {f})", calls)
        assert calls.log == [("document", "big.png")]

    async def test_refused_photo_falls_back_to_documents(self, tmp_path: Path) -> None:
        a, b = _img(tmp_path, "a.png"), _img(tmp_path, "b.png")
        calls = _Calls(photo_result=None)
        await _deliver(tmp_path, f"(send photo: {a})(send photo: {b})", calls)
        assert calls.log == [
            ("photo", 2, 42),
            ("document", "a.png"),
            ("document", "b.png"),
        ]

    async def test_rejected_and_missing_paths_are_reported(
        self, tmp_path: Path
    ) -> None:
        from kikubot.i18n import tr

        calls = _Calls()
        missing = tmp_path / "gone.png"
        await _deliver(
            tmp_path,
            f"(send photo: /auth/.credentials.json)(send file: {missing})",
            calls,
        )
        assert calls.log == [
            ("notice", tr("bot.send_file_rejected", path="/auth/.credentials.json")),
            ("notice", tr("bot.send_file_missing", path=str(missing))),
        ]

    async def test_fifo_under_a_photo_marker_never_hangs(self, tmp_path: Path) -> None:
        import os

        fifo = tmp_path / "trap.png"
        os.mkfifo(fifo)
        calls = _Calls()
        # Not a regular file: reported missing, never opened.
        await _deliver(tmp_path, f"(send photo: {fifo})", calls)
        assert calls.log[0][0] == "notice"


class TestHelpers:
    def test_has_and_strip(self) -> None:
        text = "a (send photo: /x.png) b (send file: /y.pdf)"
        assert send_markers.has_markers(text)
        assert not send_markers.has_markers("(send video: /x.mp4)")
        assert send_markers.strip_markers(text) == "a b"

    def test_photo_marker_is_plumbing_for_picker_titles(self) -> None:
        from kikubot.session import _is_machine_user_text

        assert _is_machine_user_text("(send photo: /x.png)")
