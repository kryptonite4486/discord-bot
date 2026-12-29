"""Small asyncio helpers for work on several images or uploads at once."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import TypeVar
from weakref import WeakValueDictionary

T = TypeVar("T")


async def for_each(
    items: Iterable[T], limit: int, work: Callable[[T], Awaitable[None]]
) -> None:
    """Run ``work`` on every item, at most ``limit`` at a time.

    Items start in order but may finish in any order. ``work`` handles its own
    failures: an exception it lets out cancels the rest.
    """
    todo = iter(items)

    async def worker() -> None:
        for item in todo:
            await work(item)

    async with asyncio.TaskGroup() as group:
        for _ in range(max(1, limit)):
            group.create_task(worker())


class KeyedLocks:
    """One asyncio lock per key, forgotten once nobody holds or awaits it."""

    def __init__(self) -> None:
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def __call__(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = self._locks[key] = asyncio.Lock()
        return lock
