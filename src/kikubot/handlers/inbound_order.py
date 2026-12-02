"""A topic's messages reach its agent in the order they were sent.

Under ``concurrent_updates`` every message runs its own handler, and the work
before the pane write takes very different times. A text goes out at once. A
voice note first waits for its download and transcription, a photo for its
download. The send lock serializes the writes but not their order, so a short
voice note overtook a long one sent before it, and a text overtook the voice
note before it.

So each message takes a place in its topic's line when its handler starts.
Handler tasks start in update order, and that is the order the user sent in.
The slow work (download, transcription) still runs in parallel. Only the
delivery waits until every earlier message of the topic is delivered or has
given up.

- ``in_line`` decorates a message handler. It takes the place before the
  handler's first await, holds it for the handler's run, and frees it at exit.
- ``wait_turn()`` is awaited right before a pane write: the shared
  ``deliver_user_text`` seam does it, plus the few paths that bypass it.
- ``hand_over()`` passes the place to a buffer that delivers later. The album
  and the split-paste buffers use it, so a message after an album waits for
  the album.
- ``acting_as(turn)`` lets that buffer's flush, running in another task, write
  under the place it holds.

A place a turn waits on longer than ``WAIT_CAP_SEC`` is skipped with a
WARNING, so a stuck earlier message delays the next one once, not for good.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from typing import Any, ParamSpec, TypeVar

from telegram import Update

logger = logging.getLogger(__name__)

# Longer than any honest pre-delivery step: a voice note's transcription, a
# 20 MB download, an album's own wait (album.MAX_WAIT_SEC).
WAIT_CAP_SEC = 150.0

TopicKey = tuple[int, int]  # (chat_id, thread_id or 0)

P = ParamSpec("P")
R = TypeVar("R")


class Turn:
    """One message's place in its topic's line.

    It is done once it is released AND every earlier place is done. So a
    message that delivers nothing of its own (an album's second photo) still
    holds back the messages after it until the album goes out.
    """

    __slots__ = ("key", "_prev", "_released", "_done", "_handed_over")

    def __init__(self, key: TopicKey, prev: Turn | None) -> None:
        self.key = key
        self._prev = prev
        self._released = False
        self._handed_over = False
        self._done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        if prev is not None:
            prev._done.add_done_callback(self._on_prev_done)

    def _on_prev_done(self, _fut: asyncio.Future[None]) -> None:
        self._settle()

    @property
    def done(self) -> bool:
        return self._done.done()

    def _settle(self) -> None:
        if self._done.done() or not self._released:
            return
        if self._prev is not None and not self._prev._done.done():
            return
        self._prev = None
        self._done.set_result(None)
        if _tails.get(self.key) is self:
            del _tails[self.key]

    def release(self) -> None:
        """This message is delivered or abandoned. Idempotent."""
        self._released = True
        self._settle()

    async def ready(self) -> None:
        """Wait until every earlier message of the topic is done."""
        prev = self._prev
        if prev is None or prev._done.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(prev._done), WAIT_CAP_SEC)
        except TimeoutError:
            logger.warning(
                "Inbound order %s: an earlier message still pending after %.0fs, "
                "delivering this one anyway",
                self.key,
                WAIT_CAP_SEC,
            )
            # Stop waiting on it for good, or everything after would wait too.
            self._prev = None
            self._settle()


_tails: dict[TopicKey, Turn] = {}
_current: contextvars.ContextVar[Turn | None] = contextvars.ContextVar(
    "kikubot_inbound_turn", default=None
)


def topic_key(update: Update) -> TopicKey | None:
    """The topic an update belongs to, keyed by chat (not by sender: two
    people writing into one agent's topic share its line)."""
    msg = update.message
    if msg is None or update.effective_chat is None:
        return None
    return (update.effective_chat.id, getattr(msg, "message_thread_id", None) or 0)


def take(key: TopicKey) -> Turn:
    """The next place in ``key``'s line. Synchronous on purpose: called before
    any await, the order of these calls is the order handlers started in."""
    prev = _tails.get(key)
    if prev is not None and prev.done:
        prev = None
    turn = Turn(key, prev)
    _tails[key] = turn
    return turn


def in_line(
    handler: Callable[P, Coroutine[Any, Any, R]],
) -> Callable[P, Coroutine[Any, Any, R]]:
    """Run a message handler holding a place in its topic's line.

    Reentrant: a handler that calls another decorated one (rich messages call
    the text handler) keeps its one place.
    """

    @functools.wraps(handler)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        update = args[0] if args else None
        key = topic_key(update) if isinstance(update, Update) else None
        if key is None or _current.get() is not None:
            return await handler(*args, **kwargs)
        turn = take(key)
        token = _current.set(turn)
        try:
            return await handler(*args, **kwargs)
        finally:
            _current.reset(token)
            if not turn._handed_over:
                turn.release()

    return wrapper


async def wait_turn() -> None:
    """Before a pane write: wait for the earlier messages of this topic. A
    no-op outside a message handler (callbacks, background waiters)."""
    turn = _current.get()
    if turn is not None:
        await turn.ready()


def hand_over() -> Turn | None:
    """Pass this handler's place to a buffer that will deliver later. The
    handler's exit no longer releases it: the buffer must, once it has sent."""
    turn = _current.get()
    if turn is not None:
        turn._handed_over = True
    return turn


@contextmanager
def acting_as(turn: Turn | None) -> Iterator[None]:
    """Deliver under ``turn``'s place: a buffer's flush runs in whichever task
    completed it, whose own place may come after the buffered one."""
    token = _current.set(turn)
    try:
        yield
    finally:
        _current.reset(token)


def reset_for_tests() -> None:
    """Forget every line (test isolation)."""
    _tails.clear()
