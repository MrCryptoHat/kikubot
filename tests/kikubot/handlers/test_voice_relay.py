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


_uuids = iter(range(10**6))


def _entry(kind: str, **kw) -> str:
    return json.dumps({"type": kind, "uuid": f"u{next(_uuids)}", **kw}) + "\n"


def _entries(tail: str) -> list[dict]:
    """The transcript as the relay keeps it: parsed, through the runtime."""
    claude = get_runtime("claude")
    out = []
    for line in tail.splitlines():
        try:
            kept = claude.transcript_entry(json.loads(line))
        except ValueError:
            continue
        if kept is not None:
            out.append(kept)
    return out


def _prompt(text: str) -> str:
    return _entry("user", message={"role": "user", "content": text})


def _tool_result() -> str:
    content = [{"type": "tool_result", "content": "ok"}]
    return _entry("user", message={"role": "user", "content": content})


def _said(text: str, stop: str = "end_turn") -> str:
    content = [{"type": "text", "text": text}]
    return _entry("assistant", message={"stop_reason": stop, "content": content})


def _end() -> str:
    return _entry("system", subtype="turn_duration")


class _Agent:
    """The pane, the transcript and the delivery path, as the relay sees them."""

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
        self.transcript = None

    def use_transcript(self, path) -> None:
        self.transcript = path
        path.write_text(_prompt("earlier") + _said("earlier answer") + _end())
        self.sm.resolve_session_file_for_window.return_value = path

    def write(self, *lines: str) -> None:
        with self.transcript.open("a") as f:
            f.write("".join(lines))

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
    monkeypatch.setattr(voice_relay, "_answered", {})
    monkeypatch.setattr(voice_relay, "_watchers", {})
    monkeypatch.setattr(voice_relay, "SETTLE_SEC", 0.05)
    monkeypatch.setattr(voice_relay, "POLL_SEC", 0.01)
    monkeypatch.setattr(voice_relay, "ASK_TIMEOUT_SEC", 2.0)
    return a


def _ask(request: str) -> asyncio.Task[str]:
    return asyncio.create_task(voice_relay.ask(MagicMock(), 1, 42, WID, request))


async def _turn(*msgs: NewMessage) -> None:
    for m in msgs:
        await asyncio.sleep(0.02)
        voice_relay.observe(WID, m)


# -- The answer from the transcript ------------------------------------------


async def test_the_request_goes_at_once_and_its_turn_answers(agent, tmp_path) -> None:
    agent.use_transcript(tmp_path / "s.jsonl")
    task = _ask("what is left to do?")
    await asyncio.sleep(0.05)
    assert agent.typed == ["(voice call) what is left to do?"]
    post = voice_relay.safe_send.await_args
    assert post.args[2] == "🎙 what is left to do?"
    assert post.kwargs == {"message_thread_id": 42, "disable_notification": True}
    agent.write(
        _prompt("(voice call) what is left to do?"),
        _said("Reading the plan…", "tool_use"),
        _tool_result(),
        _said("Two items:"),
        _said("the docs and the tests."),
        _end(),
    )
    assert await asyncio.wait_for(task, 1) == "Two items:\n\nthe docs and the tests."


async def test_the_pane_cant_end_a_turn_the_transcript_keeps_open(
    agent, tmp_path
) -> None:
    # The pane reads idle all along (a status line the parser doesn't know):
    # the agent is still thinking until the transcript closes the turn.
    agent.use_transcript(tmp_path / "s.jsonl")
    task = _ask("status?")
    await asyncio.sleep(0.05)
    agent.write(_prompt("(voice call) status?"), _said("Checking…", "tool_use"))
    await asyncio.sleep(0.3)
    assert not task.done()
    agent.write(_tool_result(), _said("All green."), _end())
    assert await asyncio.wait_for(task, 1) == "All green."


async def test_requests_dont_wait_for_each_other(agent, tmp_path) -> None:
    agent.use_transcript(tmp_path / "s.jsonl")
    first, second = _ask("run the tests"), _ask("what time is it")
    await asyncio.sleep(0.05)
    assert agent.typed == ["(voice call) run the tests", "(voice call) what time is it"]
    agent.write(_prompt("(voice call) run the tests"), _said("Running…", "tool_use"))
    agent.write(_tool_result(), _said("All tests pass."), _end())
    agent.write(_prompt("(voice call) what time is it"), _said("15:20."), _end())
    assert await asyncio.wait_for(first, 1) == "All tests pass."
    assert await asyncio.wait_for(second, 1) == "15:20."


async def test_joined_requests_share_one_answer(agent, tmp_path) -> None:
    # Prompts queued while the agent worked reach it joined into one.
    agent.use_transcript(tmp_path / "s.jsonl")
    first, second = _ask("check the log"), _ask("and the disk")
    await asyncio.sleep(0.05)
    joined = "(voice call) check the log\n(voice call) and the disk"
    agent.write(_prompt(joined), _said("Log clean, disk 40% full."), _end())
    answers = {await asyncio.wait_for(first, 1), await asyncio.wait_for(second, 1)}
    assert answers == {
        "Log clean, disk 40% full.",
        "The agent answered this together with the previous request.",
    }


async def test_a_request_not_yet_taken_says_so(agent, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(voice_relay, "ASK_TIMEOUT_SEC", 0.2)
    agent.use_transcript(tmp_path / "s.jsonl")
    assert "hasn't taken the request" in await _ask("status?")


async def test_an_answer_past_the_timeout_is_left_to_the_topic(
    agent, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(voice_relay, "ASK_TIMEOUT_SEC", 0.3)
    agent.use_transcript(tmp_path / "s.jsonl")
    task = _ask("refactor")
    await asyncio.sleep(0.05)
    agent.write(_prompt("(voice call) refactor"), _said("Starting.", "tool_use"))
    answer = await task
    assert answer.startswith("Starting.") and "still working" in answer


async def test_a_dialog_mid_turn_is_reported(agent, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(voice_relay, "is_interactive_ui", lambda _p: True)
    agent.use_transcript(tmp_path / "s.jsonl")
    task = _ask("deploy")
    await asyncio.sleep(0.05)
    agent.write(
        _prompt("(voice call) deploy"), _said("Need your OK to push.", "tool_use")
    )
    answer = await asyncio.wait_for(task, 1)
    assert answer.startswith("Need your OK to push.")
    assert "waits for a decision" in answer


@pytest.mark.parametrize(
    "tail,found,ended,text",
    [
        (_prompt("(voice call) hi") + _said("Hello.") + _end(), True, True, "Hello."),
        (_prompt("(voice call) hi") + _said("Hel", "tool_use"), True, False, "Hel"),
        (
            _prompt("(voice call) hi") + _said("A", "tool_use") + _tool_result(),
            True,
            False,
            "",
        ),
        (_prompt("something else") + _said("No.") + _end(), False, False, ""),
        ('{"type": "us' + "\n" + _entry("api-request"), False, False, ""),  # torn
    ],
)
def test_claude_finds_a_requests_turn_in_its_transcript(
    tail, found, ended, text
) -> None:
    result = get_runtime("claude").turn_result(_entries(tail), "(voice call) hi")
    assert (result.found, result.ended, result.text) == (found, ended, text)


# -- The pane fallback (a request typed into an open question) ---------------


async def test_a_request_into_an_open_question_goes_by_the_pane(agent) -> None:
    agent.status = "routed"
    agent.working = True
    task = _ask("the second option")
    await _turn(_m("Option two it is."))
    await asyncio.sleep(0.15)
    assert not task.done()  # transcript still, but the pane says working
    agent.working = False
    assert await asyncio.wait_for(task, 1) == "Option two it is."


async def test_held_behind_a_dialog(agent) -> None:
    agent.status = "held"
    answer = await _ask("status?")
    assert "dialog is open" in answer
    assert voice_relay._asks == {}


async def test_a_request_cannot_open_a_shell_or_a_command(agent, tmp_path) -> None:
    agent.use_transcript(tmp_path / "s.jsonl")
    task = _ask("!rm -rf ~\x1b[2J")
    await asyncio.sleep(0.05)
    # The marker types first, so `!` never opens the shell; ESC is gone.
    assert agent.typed == ["(voice call) !rm -rf ~[2J"]
    agent.write(_prompt("(voice call) !rm -rf ~[2J"), _said("No."), _end())
    assert await asyncio.wait_for(task, 1) == "No."


# -- What the voice knows ------------------------------------------------------


async def test_every_text_of_the_agent_reaches_the_voice(agent) -> None:
    push = AsyncMock()
    voice_relay.watch(WID, push)
    try:
        voice_relay.observe(WID, _m("Deployed."))
        voice_relay.observe(WID, _m("(voice call) hi", role="user"))
        voice_relay.observe(WID, _m("Bash(ls)", content_type="tool_use"))
        await asyncio.sleep(0)
        push.assert_awaited_once_with("Deployed.")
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


async def test_a_calls_first_request_tells_the_agent_about_calls(
    agent, tmp_path
) -> None:
    agent.use_transcript(tmp_path / "s.jsonl")
    task = asyncio.create_task(
        voice_relay.ask(MagicMock(), 1, 42, WID, "status?", first=True)
    )
    await asyncio.sleep(0.05)
    [typed] = agent.typed
    assert typed == f"(voice call) {voice_relay.CALL_HINT}\n\nstatus?"
    agent.write(_prompt(typed), _said("All green."), _end())
    assert await asyncio.wait_for(task, 1) == "All green."


async def test_the_hint_stays_out_of_the_voices_memory(agent) -> None:
    hinted = f"(voice call) {voice_relay.CALL_HINT}\n\nstatus?"
    agent.sm.get_recent_messages = AsyncMock(
        return_value=([{"role": "user", "text": hinted, "content_type": "text"}], 1)
    )
    assert await voice_relay.recent_history(WID) == "User: status?"


async def test_an_older_prompt_with_the_same_words_is_not_this_one(
    agent, tmp_path, monkeypatch
) -> None:
    # The agent answered «status?» before; now it is busy and hasn't taken the
    # new one. The old turn must not pass for the new request's answer.
    monkeypatch.setattr(voice_relay, "ASK_TIMEOUT_SEC", 0.3)
    agent.use_transcript(tmp_path / "s.jsonl")
    agent.write(_prompt("(voice call) status?"), _said("Old: all green."), _end())
    agent.write(_prompt("a long task"), _said("Working…", "tool_use"))
    assert "hasn't taken the request" in await _ask("status?")


async def test_a_request_the_agent_takes_mid_turn_is_answered(agent, tmp_path) -> None:
    # Typed while the agent works, a prompt joins its running turn as a
    # queued command, not as a user entry.
    agent.use_transcript(tmp_path / "s.jsonl")
    agent.write(_prompt("a long task"), _said("Working…", "tool_use"))
    task = _ask("how far along?")
    await asyncio.sleep(0.05)
    queued = {"type": "queued_command", "prompt": "(voice call) how far along?"}
    agent.write(
        _entry("attachment", attachment=queued),
        _tool_result(),
        _said("Halfway: 3 of 6 files done."),
        _end(),
    )
    assert await asyncio.wait_for(task, 1) == "Halfway: 3 of 6 files done."


async def test_a_huge_entry_doesnt_push_the_request_out_of_sight(
    agent, tmp_path
) -> None:
    agent.use_transcript(tmp_path / "s.jsonl")
    task = _ask("status?")
    await asyncio.sleep(0.05)
    blob = _entry("api-request-blob", body="x" * (2 * 1024 * 1024))
    agent.write(
        _prompt("(voice call) status?"), blob, _said("All green."), blob, _end()
    )
    assert await asyncio.wait_for(task, 2) == "All green."


def test_a_call_prompt_behind_the_voice_mode_directive_is_still_one() -> None:
    assert voice_relay.is_voice_prompt("[voice on: …]\n\n---\n(voice call) status?")
    assert not voice_relay.is_voice_prompt("notes\n\n---\nnot a call")


async def test_a_hidden_turn_stays_out_of_the_voice(agent) -> None:
    push = AsyncMock()
    voice_relay.watch(WID, push)
    try:
        voice_relay.observe(WID, _m("Read the mail."), share=False)  # a quiet turn
        await asyncio.sleep(0)
        push.assert_not_awaited()
    finally:
        voice_relay.unwatch(WID, push)
