"""The agent's `(save link: …)` / `(drop link: …)` markers: what the chat shows
in their place, and what reaches the project's list."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kikubot import bot, project_links
from kikubot.handlers import link_markers, quiet_turn
from kikubot.project_links import LinkStore, Project
from kikubot.session_monitor import NewMessage

P = Project("dir:/home/user/project", "project")


@pytest.fixture
def store(tmp_path, monkeypatch) -> LinkStore:
    monkeypatch.setattr(project_links, "kikubot_dir", lambda: tmp_path)
    fresh = LinkStore()
    monkeypatch.setattr(link_markers, "store", fresh)
    monkeypatch.setattr(
        link_markers,
        "session_manager",
        SimpleNamespace(topic_project=AsyncMock(return_value=P)),
    )
    return fresh


async def _apply(text: str) -> str:
    return await link_markers.apply_link_markers(111, 42, text)


async def test_saved_link_is_shown_as_a_link(store):
    shown = await _apply(
        "Готово.\n(save link: https://a.example/x | Панель | цифры за день)\nЕщё текст"
    )
    assert shown == "Готово.\n📌 [Панель](https://a.example/x)\nЕщё текст"
    (link,) = store.links(P.source)
    assert (link.title, link.note, link.thread) == ("Панель", "цифры за день", 42)


async def test_parentheses_inside_stay_whole(store):
    shown = await _apply(
        "(save link: https://a.example/w_(x) | Wiki (prod) | see (a) and (b)) next"
    )
    assert shown == "📌 [Wiki (prod)](https://a.example/w_%28x%29) next"
    (link,) = store.links(P.source)
    assert link.url == "https://a.example/w_(x)" and link.note == "see (a) and (b)"


async def test_title_and_note_are_optional(store):
    assert await _apply("(save link: https://a.example/)") == (
        "📌 [a.example](https://a.example/)"
    )


async def test_a_title_cannot_break_the_link(store):
    shown = await _apply("(save link: https://a.example/ | [x](https://evil.example))")
    assert shown.startswith("📌 [x(https://evil.example)](https://a.example/)")


@pytest.mark.parametrize(
    "text",
    [
        "Write `(save link: https://a.example/ | A)` on its own line",
        "```\n(save link: https://a.example/ | A)\n```",
        "(save link: https://a.example/ | never closed",
        "nothing here",
    ],
)
async def test_quoted_or_unfinished_is_just_text(store, text):
    assert await _apply(text) == text
    assert store.links(P.source) == []


async def test_a_refused_address_is_said_in_the_chat(store):
    shown = await _apply("(save link: http://localhost:3000 | Dev)")
    assert "http://localhost:3000" in shown and "save link" not in shown
    assert store.links(P.source) == []


async def test_drop(store):
    await _apply("(save link: https://a.example/ | Панель)")
    assert "Панель" in await _apply("(drop link: https://a.example/)")
    assert store.links(P.source) == []
    assert "https://a.example/" in await _apply("(drop link: https://a.example/)")


async def test_a_topic_without_a_project_says_so(store):
    link_markers.session_manager.topic_project.return_value = None
    shown = await _apply("(save link: https://a.example/ | A)")
    assert "https://a.example/" in shown and "📌" not in shown


async def test_several_markers_in_one_reply(store):
    await _apply(
        "- (save link: https://a.example/ | A)\n- (save link: https://b.example/ | B)"
    )
    assert {x.title for x in store.links(P.source)} == {"A", "B"}


async def _relay(*texts: str) -> AsyncMock:
    """Assistant texts through the bot's own path; what it queues for the chat."""
    sm = MagicMock()
    sm.find_users_for_session = AsyncMock(return_value=[(111, "@3", 42)])
    enqueue = AsyncMock()
    with (
        patch.object(bot, "session_manager", sm),
        patch.object(bot, "enqueue_content_message", enqueue),
        patch.object(bot, "_bump_read_offset_to_eof", AsyncMock()),
    ):
        for text in texts:
            role = "user" if text.startswith("(quiet turn)") else "assistant"
            msg = NewMessage(session_id="s", text=text, is_complete=True, role=role)
            await bot.handle_new_message(msg, AsyncMock())
    return enqueue


async def test_the_chat_gets_the_link_not_the_marker(store):
    enqueue = await _relay("Готово.\n(save link: https://a.example/ | Панель)")
    (call,) = enqueue.await_args_list
    sent = "\n".join(call.kwargs["parts"])
    assert "Панель" in sent and "save link" not in sent
    assert len(store.links(P.source)) == 1


async def test_a_link_saved_in_a_quiet_turn_is_kept(store, monkeypatch):
    monkeypatch.setattr(quiet_turn, "_turns", {})
    enqueue = await _relay(
        "(quiet turn) wake up", "(save link: https://a.example/ | A)", "Done."
    )
    enqueue.assert_not_awaited()
    assert len(store.links(P.source)) == 1
