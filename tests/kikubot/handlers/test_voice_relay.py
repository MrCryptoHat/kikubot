"""A voice call's requests to a Claude Code agent, and the agent's answers back."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from kikubot import bot
from kikubot.handlers import voice_relay
from kikubot.runtimes import get_runtime
from kikubot.session_monitor import NewMessage

IDLE = "out\n" + "─" * 40 + "\n  ❯ \n" + "─" * 40 + "\n"
WID = "@3"


def _m(text: str, **kw) -> NewMessage:
    return NewMessage(session_id="s", text=text, is_complete=True, **kw)


class _Agent:
    """The pane and the delivery path, as the relay sees them."""

    def __init__(self, status: str = "sent") -> None:
        self.status = status
        self.typed: list[str] = []
        self.working = False
        self.pane = IDLE
        self.sm = MagicMock()
        self.sm.capture_pane = AsyncMock(side_effect=lambda _w: self.pane)
        self.sm.is_agent_working.side_effect = lambda _w, _p: self.working
        self.sm.resolve_chat_id.return_value = -100
        self.sm.window_runtime.return_value = "claude"
        # No transcript by default: the pane decides (a runtime without marks).
        self.sm.resolve_session_file_for_window.return_value = None

    async def deliver(self, _uid, _thread, _wid, text, *, bot=None):
        self.typed.append(text)
        return self.status, ""


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch):
    a = _Agent()
    monkeypatch.setattr(voice_relay, "session_manager", a.sm)
    monkeypatch.setattr(voice_relay, "deliver_user_text", a.deliver)
    monkeypatch.setattr(voice_relay, "safe_send", AsyncMock())
    monkeypatch.setattr(voice_relay, "_asks", {})
    monkeypatch.setattr(voice_relay, "SETTLE_SEC", 0.05)
    monkeypatch.setattr(voice_relay, "POLL_SEC", 0.01)
    return a


async def _turn(*msgs: NewMessage) -> None:
    for m in msgs:
        await asyncio.sleep(0.02)
        voice_relay.observe(WID, m)


async def test_the_turn_answers_and_interim_texts_go_on_at_once(agent) -> None:
    progress = AsyncMock()
    task = asyncio.create_task(
        voice_relay.ask(
            MagicMock(), 1, 42, WID, "what is left to do?", progress=progress
        )
    )
    await asyncio.sleep(0.02)
    assert agent.typed == ["(voice call) what is left to do?"]
    await _turn(
        _m("(voice call) what is left to do?", role="user"),
        _m("Reading the plan…"),
        _m("Two items: the docs and the tests."),
    )
    assert await task == "Two items: the docs and the tests."
    progress.assert_awaited_once_with("Reading the plan…")
    post = voice_relay.safe_send.await_args
    assert post.args[2] == "🎙 what is left to do?"
    assert post.kwargs == {"message_thread_id": 42, "disable_notification": True}


async def test_texts_of_an_earlier_turn_are_not_the_answer(agent) -> None:
    task = asyncio.create_task(voice_relay.ask(MagicMock(), 1, 42, WID, "status?"))
    await _turn(
        _m("finishing the earlier task"),  # before our prompt is taken
        _m("(voice call) status?", role="user"),
        _m("All green."),
    )
    assert await task == "All green."


async def test_a_busy_agent_is_waited_for(agent) -> None:
    agent.working = True
    task = asyncio.create_task(voice_relay.ask(MagicMock(), 1, 42, WID, "status?"))
    await _turn(_m("(voice call) status?", role="user"), _m("All green."))
    await asyncio.sleep(0.15)
    assert not task.done()  # transcript still, but the pane says working
    agent.working = False
    assert await task == "All green."


async def test_a_dialog_mid_turn_is_reported(agent, monkeypatch) -> None:
    monkeypatch.setattr(voice_relay, "is_interactive_ui", lambda _p: True)
    task = asyncio.create_task(voice_relay.ask(MagicMock(), 1, 42, WID, "deploy"))
    await _turn(_m("(voice call) deploy", role="user"), _m("Need your OK to push."))
    answer = await task
    assert answer.startswith("Need your OK to push.")
    assert "waits for a decision" in answer


async def test_an_answer_past_the_timeout_is_left_to_the_topic(
    agent, monkeypatch
) -> None:
    monkeypatch.setattr(voice_relay, "ASK_TIMEOUT_SEC", 0.2)
    agent.working = True
    task = asyncio.create_task(voice_relay.ask(MagicMock(), 1, 42, WID, "refactor"))
    await _turn(_m("(voice call) refactor", role="user"), _m("Starting."))
    answer = await task
    assert answer.startswith("Starting.") and "still working" in answer


async def test_a_prompt_never_taken_says_so(agent, monkeypatch) -> None:
    monkeypatch.setattr(voice_relay, "ASK_TIMEOUT_SEC", 0.1)
    answer = await voice_relay.ask(MagicMock(), 1, 42, WID, "status?")
    assert "hasn't taken the request" in answer


async def test_held_behind_a_dialog(agent) -> None:
    agent.status = "held"
    answer = await voice_relay.ask(MagicMock(), 1, 42, WID, "status?")
    assert "dialog is open" in answer
    assert voice_relay._asks == {}


async def test_one_request_at_a_time_per_agent(agent) -> None:
    first = asyncio.create_task(voice_relay.ask(MagicMock(), 1, 42, WID, "one"))
    await asyncio.sleep(0.02)
    second = await voice_relay.ask(MagicMock(), 1, 42, WID, "two")
    assert "previous request" in second
    await _turn(_m("(voice call) one", role="user"), _m("Done."))
    assert await first == "Done."


async def test_a_request_cannot_open_a_shell_or_a_command(agent) -> None:
    await asyncio.wait_for(
        asyncio.gather(
            voice_relay.ask(MagicMock(), 1, 42, WID, "!rm -rf ~\x1b[2J"),
            _turn(_m("(voice call) !rm -rf ~[2J", role="user"), _m("No.")),
        ),
        2,
    )
    # The marker types first, so `!` never opens the shell; ESC is gone.
    assert agent.typed == ["(voice call) !rm -rf ~[2J"]


def test_the_monitor_lets_a_call_prompt_through() -> None:
    from kikubot.session_monitor import _opens_quiet_turn

    assert _opens_quiet_turn("(voice call) what is left?")
    assert not _opens_quiet_turn("hello (voice call)")


async def test_the_chat_never_shows_a_call_prompt() -> None:
    sm = MagicMock()
    sm.find_users_for_session = AsyncMock(return_value=[(1, WID, 42)])
    enqueue = AsyncMock()
    with (
        patch.object(bot, "session_manager", sm),
        patch.object(bot, "enqueue_content_message", enqueue),
        patch.object(bot, "_bump_read_offset_to_eof", AsyncMock()),
    ):
        await bot.handle_new_message(_m("(voice call) hi", role="user"), MagicMock())
    enqueue.assert_not_awaited()


def _entry(kind: str, **kw) -> str:
    return json.dumps({"type": kind, **kw}) + "\n"


def _assistant(stop: str) -> str:
    return _entry("assistant", message={"stop_reason": stop, "content": []})


@pytest.mark.parametrize(
    "tail,ended",
    [
        (_assistant("end_turn") + _entry("system", subtype="turn_duration"), True),
        (_assistant("end_turn") + _entry("last-prompt") + _entry("custom-title"), True),
        (_assistant("tool_use"), False),
        (_assistant("tool_use") + _entry("user"), False),  # a tool result
        (
            _entry("system", subtype="turn_duration") + _entry("user"),
            False,
        ),  # next turn
        ('{"type": "assist' + "\n" + _entry("api-request"), False),  # torn, nothing
    ],
)
def test_claude_reads_the_turns_end_from_its_transcript(tail, ended) -> None:
    assert get_runtime("claude").turn_ended(tail) is ended


async def test_the_transcripts_end_mark_decides_not_the_pane(
    agent, monkeypatch, tmp_path
) -> None:
    # The pane reads idle all along (a status line the parser doesn't know):
    # the agent is still thinking until the transcript closes the turn.
    transcript = tmp_path / "s.jsonl"
    transcript.write_text(_entry("user") + _assistant("tool_use"))
    agent.sm.resolve_session_file_for_window.return_value = transcript
    monkeypatch.setattr(voice_relay.config, "monitor_poll_interval", 0.05)
    task = asyncio.create_task(voice_relay.ask(MagicMock(), 1, 42, WID, "status?"))
    await _turn(_m("(voice call) status?", role="user"), _m("Reading the plan…"))
    await asyncio.sleep(0.3)
    assert not task.done()
    with transcript.open("a") as f:
        f.write(_assistant("end_turn") + _entry("system", subtype="turn_duration"))
    voice_relay.observe(WID, _m("All green."))
    assert await asyncio.wait_for(task, 2) == "All green."


def _assistant_text(text: str, stop: str = "end_turn") -> str:
    return _entry(
        "assistant",
        message={"stop_reason": stop, "content": [{"type": "text", "text": text}]},
    )


def test_claude_reads_the_turns_last_text() -> None:
    tail = (
        _entry("user")
        + _assistant_text("Reading the plan…", "tool_use")
        + _entry("user")  # the tool's result
        + _assistant_text("Two items left:")
        + _assistant_text("docs and tests.")
        + _entry("system", subtype="turn_duration")
    )
    claude = get_runtime("claude")
    assert claude.turn_final_text(tail) == "Two items left:\n\ndocs and tests."
    assert claude.turn_final_text(_entry("user")) is None


async def test_the_answer_comes_straight_from_the_transcript(agent, tmp_path) -> None:
    # The monitor hasn't passed the last text on yet; the transcript has it.
    transcript = tmp_path / "s.jsonl"
    transcript.write_text(_entry("user"))
    agent.sm.resolve_session_file_for_window.return_value = transcript
    task = asyncio.create_task(voice_relay.ask(MagicMock(), 1, 42, WID, "status?"))
    await _turn(_m("(voice call) status?", role="user"))
    with transcript.open("a") as f:
        f.write(
            _assistant_text("All green.") + _entry("system", subtype="turn_duration")
        )
    assert await asyncio.wait_for(task, 1) == "All green."


async def test_texts_outside_a_request_reach_the_voice(agent) -> None:
    push = AsyncMock()
    voice_relay.watch(WID, push)
    try:
        voice_relay.observe(WID, _m("Deployed."))
        voice_relay.observe(WID, _m("(voice call) hi", role="user"))
        await asyncio.sleep(0)
        push.assert_awaited_once_with("Deployed.")
        # Within a request, its own texts go on as interim instead.
        voice_relay._asks[WID] = voice_relay._Ask(needle="x")
        voice_relay.observe(WID, _m("Working on it."))
        await asyncio.sleep(0)
        assert push.await_count == 1
    finally:
        voice_relay.unwatch(WID, push)
    assert WID not in voice_relay._watchers


async def test_the_voice_starts_with_the_topics_recent_conversation(agent) -> None:
    agent.sm.get_recent_messages = AsyncMock(
        return_value=(
            [
                {"role": "user", "text": "(quiet turn) mail", "content_type": "text"},
                {"role": "user", "text": "fix the panel", "content_type": "text"},
                {"role": "assistant", "text": "Bash(ls)", "content_type": "tool_use"},
                {"role": "assistant", "text": "Fixed.", "content_type": "text"},
                {
                    "role": "user",
                    "text": "(voice call) and now?",
                    "content_type": "text",
                },
            ],
            5,
        )
    )
    history = await voice_relay.recent_history(WID)
    assert history == "User: fix the panel\n\nAgent: Fixed.\n\nUser: and now?"
    assert voice_relay.voice_memory(history).endswith(history)
