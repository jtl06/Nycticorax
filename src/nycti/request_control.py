from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any, TypeVar

RequestKey = tuple[int, int]
T = TypeVar("T")
MAX_UPDATES = 3


class RequestBusy(RuntimeError):
    """Another request owns this channel/user pair."""


class RequestCancelled(Exception):
    """A user stopped work with /cancel, not a parent task shutting down."""


@dataclass(slots=True, repr=False)
class RequestUpdates:
    """Bounded, same-author additions to a single turn. All access is on the bot event loop."""

    source_id: int
    progress_id: int | None = None
    closed: bool = False
    _received: dict[int, str] = field(default_factory=dict, init=False)
    _consumed: int = 0

    @property
    def message_ids(self) -> tuple[int, ...]:
        return tuple(self._received)

    def offer(self, message_id: int, text: str, *, reply_to: int | None = None) -> bool:
        if message_id in self._received or message_id == self.source_id:
            return True  # Duplicate gateway delivery.
        if (self.closed or message_id < max(self._received, default=self.source_id) or not text.strip() or len(text) > 2000
                or len(self._received) >= MAX_UPDATES or reply_to not in (None, self.source_id, self.progress_id)):
            return False
        self._received[message_id] = text
        return True

    def take(self) -> list[str]:
        pending = list(self._received.values())[self._consumed:]
        self._consumed = len(self._received)
        return pending


class ActiveRequestRegistry:
    def __init__(self) -> None:
        self._tasks: dict[RequestKey, asyncio.Task[Any]] = {}
        self._updates: dict[RequestKey, RequestUpdates] = {}
        self._closed = False

    def has_active(self, key: RequestKey) -> bool:
        return key in self._tasks

    def __len__(self) -> int:
        return len(self._tasks)

    def steer(self, key: RequestKey, message_id: int, text: str, *, reply_to: int | None = None) -> bool:
        task = self._tasks.get(key)
        updates = self._updates.get(key)
        return (task is not None and not task.done() and not task.cancelling() and updates is not None
                and updates.offer(message_id, text, reply_to=reply_to))

    async def run(
        self, key: RequestKey, work: Coroutine[Any, Any, T], *, updates: RequestUpdates | None = None,
    ) -> T:
        """Reserve before the first await and release on every exit path."""
        if self._closed or key in self._tasks:
            work.close()
            if self._closed:
                raise asyncio.CancelledError
            raise RequestBusy
        task = self._tasks[key] = asyncio.create_task(work)
        if updates is not None:
            self._updates[key] = updates
        try:
            return await task
        except asyncio.CancelledError:
            parent = asyncio.current_task()
            if self._closed or (parent is not None and parent.cancelling()):
                raise
            raise RequestCancelled from None
        finally:
            self._updates.pop(key, None)
            del self._tasks[key]

    def cancel(self, key: RequestKey) -> bool:
        task = self._tasks.get(key)
        return task is not None and not task.cancelling() and task.cancel()

    def cancel_all(self) -> int:
        return sum(self.cancel(key) for key in self._tasks)

    async def close(self) -> None:
        self._closed = True
        self.cancel_all()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
