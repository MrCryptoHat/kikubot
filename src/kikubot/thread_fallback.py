"""Reach a live forum topic whose ``message_thread_id`` Telegram refuses.

Some freshly created topics stay unreachable for good: every send naming the
thread fails with «Message thread not found», while the topic is open (the
``reopenForumTopic`` probe says so), the user's messages in it arrive, and a
reply to the topic's root message lands in it (2026-12-28; seen on topics the
bot answered within half a second of their creation). Without a way around, the
bot is mute there, and the error reads as «topic deleted», which ends its agent.

:class:`ThreadFallback` wraps the API call at the rate limiter's seam, so every
kind of send is covered. A refused send is repeated as a reply to the topic's
root message (its id is the thread id) with no thread id, and that topic goes
this way from then on. ``allow_sending_without_reply`` is off: in a topic that
is really deleted the reply fails too, and the original error is raised instead
of the message landing in General.
"""

import logging
from collections.abc import Callable, Coroutine
from typing import Any

from telegram._utils.types import JSONDict
from telegram.error import BadRequest

logger = logging.getLogger(__name__)

ApiResult = bool | JSONDict | list[JSONDict]
ApiCall = Callable[..., Coroutine[Any, Any, ApiResult]]

_REFUSED = "message thread not found"


def _takes_reply(endpoint: str) -> bool:
    """True for sends that accept ``reply_parameters``."""
    if endpoint == "sendChatAction":
        return False
    return endpoint.startswith("send") or endpoint == "copyMessage"


def _as_root_reply(data: dict[str, Any], thread_id: Any) -> dict[str, Any]:
    # A quote of another message is lost: it could be one that allows sending
    # without the reply, which would put the message into General.
    out = {k: v for k, v in data.items() if k != "message_thread_id"}
    out["reply_parameters"] = {
        "message_id": thread_id,
        "allow_sending_without_reply": False,
    }
    return out


class ThreadFallback:
    """Remembers the refused topics and rewrites the sends into them."""

    def __init__(self) -> None:
        self._refused: set[tuple[Any, Any]] = set()

    def wrap(self, callback: ApiCall, endpoint: str, data: dict[str, Any]) -> ApiCall:
        """``callback`` that falls back to the topic's root message.

        ``data`` is the payload as it sits in the callback's arguments; it is
        replaced there, never mutated.
        """
        thread_id = data.get("message_thread_id")
        if thread_id is None or not _takes_reply(endpoint):
            return callback
        key = (data.get("chat_id"), thread_id)

        async def call(*args: Any, **kwargs: Any) -> ApiResult:
            rooted = _as_root_reply(data, thread_id)

            async def send_rooted() -> ApiResult:
                return await callback(
                    *(rooted if a is data else a for a in args),
                    **{k: rooted if v is data else v for k, v in kwargs.items()},
                )

            if key in self._refused:
                try:
                    return await send_rooted()
                except BadRequest:
                    # The payload's own fault, or the topic is gone by now: the
                    # plain send below tells which.
                    self._refused.discard(key)
            try:
                return await callback(*args, **kwargs)
            except BadRequest as e:
                if _REFUSED not in str(e).lower():
                    raise
                try:
                    result = await send_rooted()
                except BadRequest as root_error:
                    if "repl" in str(root_error).lower():
                        raise e from root_error  # no root message: deleted topic
                    # The topic is reachable, the payload isn't valid. Raising
                    # the first error would report a live topic as deleted.
                    self._refused.add(key)
                    raise
                self._refused.add(key)
                logger.warning(
                    "Topic %s refuses its thread id on %s; sending as replies "
                    "to its first message",
                    thread_id,
                    endpoint,
                )
                return result

        return call
