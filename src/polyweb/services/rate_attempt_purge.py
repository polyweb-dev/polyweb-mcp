"""Periodic background purge of expired ``provider_rate_attempts`` rows."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
from collections.abc import Callable
from datetime import UTC, datetime

from polyweb.persistence.limit_repository import LimitRepository

logger = logging.getLogger(__name__)
DEFAULT_RATE_ATTEMPT_PURGE_INTERVAL_SECONDS = 300.0


def rate_attempt_purge_interval_seconds() -> float:
    """Return the configured sweep interval in seconds from environment or default."""
    raw = os.environ.get("POLYWEB_RATE_ATTEMPT_PURGE_SECONDS")
    try:
        configured = float(raw) if raw is not None else DEFAULT_RATE_ATTEMPT_PURGE_INTERVAL_SECONDS
    except ValueError:
        return DEFAULT_RATE_ATTEMPT_PURGE_INTERVAL_SECONDS
    if not math.isfinite(configured):
        return DEFAULT_RATE_ATTEMPT_PURGE_INTERVAL_SECONDS
    return max(1.0, min(86_400.0, configured))


class RateAttemptPurgeService:
    """Run the scheduled expired-rate-attempt purge for one runtime generation."""

    def __init__(
        self,
        repository: LimitRepository | None,
        *,
        clock: Callable[[], datetime] | None = None,
        interval_seconds: float | None = None,
        enabled: bool = True,
    ) -> None:
        if interval_seconds is None:
            interval = rate_attempt_purge_interval_seconds()
        elif (
            isinstance(interval_seconds, bool)
            or not isinstance(interval_seconds, (int, float))
            or not math.isfinite(interval_seconds)
            or interval_seconds <= 0.0
        ):
            raise ValueError("interval_seconds must be a positive finite number")
        else:
            interval = float(interval_seconds)
        self._repository = repository
        self._clock = clock or (lambda: datetime.now(UTC))
        self._interval = interval
        self._enabled = enabled

    @property
    def interval_seconds(self) -> float:
        return self._interval

    async def purge_once(self, now: datetime | None = None) -> int:
        if not self._enabled or self._repository is None:
            return 0
        return await self._repository.purge_expired_attempts(now or self._clock())

    async def run(self, stop: asyncio.Event) -> None:
        if not self._enabled or self._repository is None:
            return
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            if stop.is_set():
                break
            try:
                await self.purge_once()
            except Exception:
                logger.warning("rate attempt purge tick failed", exc_info=True)
