"""Async single-flight request coalescer to prevent cache stampedes.

When N concurrent callers miss on the same cache key simultaneously, only the
first caller (the leader) executes the upstream provider work; all other
waiters share its result. If one waiter cancels, the leader keeps running for
the remaining waiters. When *every* waiter has cancelled, the underlying flight
task is cancelled and drained cleanly so shielded capacity cleanup completes
before callers exit or services close.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from typing import Any, cast


@dataclass
class _Flight:
    task: asyncio.Task[Any]
    waiters: int = 0


class SingleFlightCoalescer:
    """Coalesce concurrent async work sharing a string key."""

    def __init__(self) -> None:
        self._flights: dict[str, _Flight] = {}
        self._all_tasks: set[asyncio.Task[Any]] = set()

    async def do[T](
        self,
        key: str,
        fn: Callable[[], Awaitable[T]],
    ) -> tuple[T, bool]:
        """Run ``fn`` once per concurrent ``key``; return ``(result, coalesced)``.

        ``coalesced`` is ``False`` for the leader that ran ``fn`` and ``True``
        for every follower that joined an existing in-flight execution.
        """

        flight, coalesced = self._get_or_start_flight(key, fn)
        flight.waiters += 1
        try:
            result = await asyncio.shield(flight.task)
            return cast(T, result), coalesced
        finally:
            await self._release_waiter(key, flight)

    def _get_or_start_flight[T](
        self,
        key: str,
        fn: Callable[[], Awaitable[T]],
    ) -> tuple[_Flight, bool]:
        existing = self._flights.get(key)
        if existing is not None and not existing.task.done():
            return existing, True
        task: asyncio.Task[Any] = asyncio.create_task(self._run(fn))
        flight = _Flight(task=task)
        self._flights[key] = flight
        self._all_tasks.add(task)
        task.add_done_callback(partial(self._on_flight_done, key, flight))
        return flight, False

    def _on_flight_done(
        self,
        key: str,
        flight: _Flight,
        finished: asyncio.Task[Any],
    ) -> None:
        if self._flights.get(key) is flight:
            self._flights.pop(key, None)
        self._all_tasks.discard(finished)
        if not finished.cancelled():
            # Retrieve any unhandled exception so asyncio never logs
            # "Task exception was never retrieved" when waiters leave.
            finished.exception()

    async def _release_waiter(self, key: str, flight: _Flight) -> None:
        flight.waiters -= 1
        if flight.waiters > 0:
            return
        if self._flights.get(key) is flight:
            self._flights.pop(key, None)
        if not flight.task.done():
            flight.task.cancel()
            # Wait for the cancelled flight's shielded cleanup to finish
            # so no orphaned capacity reservation outlives this call.
            with suppress(BaseException):
                await flight.task

    async def aclose(self) -> None:
        """Cancel and drain all active or cancelling flights until idle."""

        while self._all_tasks:
            self._flights.clear()
            tasks = tuple(self._all_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._all_tasks.difference_update(tasks)

    @staticmethod
    async def _run[T](fn: Callable[[], Awaitable[T]]) -> T:
        return await fn()


__all__ = ["SingleFlightCoalescer"]
