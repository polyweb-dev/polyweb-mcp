"""Async single-flight request coalescer to prevent cache stampedes.

When N concurrent callers miss on the same cache key simultaneously, only the
first caller (the leader) executes the upstream provider work; all other
waiters share its result. If one waiter cancels, the leader keeps running for
the remaining waiters. Only when *every* waiter has cancelled does the leader
cancel cleanly.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast


@dataclass
class _Flight:
    task: asyncio.Task[Any]
    waiters: int = 0


class SingleFlightCoalescer:
    """Coalesce concurrent async work sharing a string key."""

    def __init__(self) -> None:
        self._flights: dict[str, _Flight] = {}

    @property
    def in_flight_count(self) -> int:
        """Return the number of distinct keys currently executing."""

        return len(self._flights)

    async def do[T](
        self,
        key: str,
        fn: Callable[[], Awaitable[T]],
    ) -> tuple[T, bool]:
        """Run ``fn`` once per concurrent ``key``; return ``(result, coalesced)``.

        ``coalesced`` is ``False`` for the leader that ran ``fn`` and ``True``
        for every follower that joined an existing in-flight execution.
        """

        existing = self._flights.get(key)
        coalesced = existing is not None
        if existing is None:
            flight = _Flight(task=asyncio.create_task(self._run(fn)))
            self._flights[key] = flight

            def _cleanup(_finished: asyncio.Task[Any]) -> None:
                if self._flights.get(key) is flight:
                    self._flights.pop(key, None)

            flight.task.add_done_callback(_cleanup)
        else:
            flight = existing

        flight.waiters += 1
        try:
            result = await asyncio.shield(flight.task)
            return cast(T, result), coalesced
        finally:
            flight.waiters -= 1
            if flight.waiters <= 0 and not flight.task.done():
                flight.task.cancel()
                if self._flights.get(key) is flight:
                    self._flights.pop(key, None)

    @staticmethod
    async def _run[T](fn: Callable[[], Awaitable[T]]) -> T:
        return await fn()


__all__ = ["SingleFlightCoalescer"]
