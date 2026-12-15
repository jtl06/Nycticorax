from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

RequestKey = tuple[int, int]
T = TypeVar("T")


class RequestBusy(RuntimeError):
    """Another request owns this channel/user pair."""


class RequestCancelled(Exception):
    """A user stopped work with /cancel, not a parent task shutting down."""


class ActiveRequestRegistry:
    def __init__(self) -> None:
        self._tasks: dict[RequestKey, asyncio.Task[Any]] = {}
        self._closed = False

    def has_active(self, key: RequestKey) -> bool:
        return key in self._tasks

    def __len__(self) -> int:
        return len(self._tasks)

    async def run(self, key: RequestKey, work: Coroutine[Any, Any, T]) -> T:
        """Reserve before the first await and release on every exit path."""
        if self._closed or key in self._tasks:
            work.close()
            if self._closed:
                raise asyncio.CancelledError
            raise RequestBusy
        task = self._tasks[key] = asyncio.create_task(work)
        try:
            return await task
        except asyncio.CancelledError:
            parent = asyncio.current_task()
            if self._closed or (parent is not None and parent.cancelling()):
                raise
            raise RequestCancelled from None
        finally:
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
