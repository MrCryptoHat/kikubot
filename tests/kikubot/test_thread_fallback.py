"""Tests for ThreadFallback: a live topic whose thread id Telegram refuses."""

from __future__ import annotations

from typing import Any

import pytest
from telegram import ReplyParameters
from telegram.error import BadRequest, RetryAfter
from telegram.ext import ExtBot

from kikubot.handlers.message_sender import is_topic_gone_error
from kikubot.rate_limiter import KikubotRateLimiter

CHAT, THREAD = -100111, 7
REFUSED = "Message thread not found"


class FakeTelegram:
    """Answers the way Telegram did: by thread id refused, by root accepted."""

    def __init__(self, *, thread: str = REFUSED, root: str = "") -> None:
        self.thread, self.root = thread, root
        self.sent: list[dict[str, Any]] = []

    async def __call__(self, endpoint: str, data: dict[str, Any], **_: Any) -> bool:
        self.sent.append(data)
        error = self.thread if "message_thread_id" in data else self.root
        if error:
            raise BadRequest(error)
        return True


async def _send(
    limiter: KikubotRateLimiter,
    api: Any,
    endpoint: str = "sendMessage",
    **extra: Any,
) -> Any:
    data = {"chat_id": CHAT, "message_thread_id": THREAD, "text": "hi", **extra}
    return await limiter.process_request(
        callback=api,
        args=(endpoint, data),
        kwargs={},
        endpoint=endpoint,
        data=data,
        rate_limit_args=None,
    )


async def test_refused_topic_is_reached_through_its_root_message():
    api = FakeTelegram()
    assert await _send(KikubotRateLimiter(), api) is True
    assert api.sent[0]["message_thread_id"] == THREAD
    assert api.sent[1] == {
        "chat_id": CHAT,
        "text": "hi",
        "reply_parameters": {
            "message_id": THREAD,
            "allow_sending_without_reply": False,
        },
    }


async def test_the_topic_is_remembered():
    limiter, api = KikubotRateLimiter(), FakeTelegram()
    await _send(limiter, api)
    await _send(limiter, api, endpoint="sendPhoto")
    assert len(api.sent) == 3
    assert "message_thread_id" not in api.sent[2]


async def test_an_optional_quote_never_leaks_into_general():
    api = FakeTelegram()
    quote = ReplyParameters(5, allow_sending_without_reply=True)
    await _send(KikubotRateLimiter(), api, reply_parameters=quote)
    assert api.sent[1]["reply_parameters"]["message_id"] == THREAD


async def test_a_deleted_topic_still_reads_as_deleted():
    api = FakeTelegram(root="Message to be replied not found")
    with pytest.raises(BadRequest) as e:
        await _send(KikubotRateLimiter(), api)
    assert is_topic_gone_error(e.value)


async def test_a_topic_deleted_later_reads_as_deleted():
    limiter, api = KikubotRateLimiter(), FakeTelegram()
    await _send(limiter, api)
    api.root = "Message to be replied not found"
    with pytest.raises(BadRequest) as e:
        await _send(limiter, api)
    assert is_topic_gone_error(e.value)


async def test_bad_markup_in_a_refused_topic_is_not_a_deleted_topic():
    """The caller retries as plain text; «topic gone» would end the agent."""
    limiter, api = KikubotRateLimiter(), FakeTelegram(root="Can't parse entities")
    for _ in range(2):
        with pytest.raises(BadRequest) as e:
            await _send(limiter, api)
        assert not is_topic_gone_error(e.value)
    api.root = ""
    assert await _send(limiter, api) is True


@pytest.mark.parametrize("endpoint", ["sendChatAction", "reopenForumTopic"])
async def test_calls_without_a_reply_are_left_alone(endpoint: str):
    api = FakeTelegram()
    with pytest.raises(BadRequest):
        await _send(KikubotRateLimiter(), api, endpoint=endpoint)
    assert len(api.sent) == 1


async def test_other_errors_pass_through():
    api = FakeTelegram(thread="Chat not found")
    with pytest.raises(BadRequest, match="Chat not found"):
        await _send(KikubotRateLimiter(), api)
    assert len(api.sent) == 1

    async def flooded(*_: Any, **__: Any) -> bool:
        raise RetryAfter(5)

    with pytest.raises(RetryAfter):
        await _send(KikubotRateLimiter(max_retries=0), flooded)


async def test_the_seam_in_ptb(monkeypatch: pytest.MonkeyPatch):
    """PTB hands the payload over in the callback's own arguments."""
    from telegram import Bot

    api = FakeTelegram()

    async def do_post(self: Any, endpoint: str, data: dict[str, Any], **kw: Any) -> Any:
        return await api(endpoint, data, **kw)

    monkeypatch.setattr(Bot, "_do_post", do_post)
    bot = ExtBot("1:x", rate_limiter=KikubotRateLimiter())
    await bot.send_chat_action(CHAT, "typing")
    await bot._post(
        "sendMessage", {"chat_id": CHAT, "message_thread_id": THREAD, "text": "hi"}
    )
    assert api.sent[-1]["reply_parameters"]["message_id"] == THREAD
