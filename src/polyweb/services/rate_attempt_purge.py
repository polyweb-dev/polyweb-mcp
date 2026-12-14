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
    d = DEFAULT_RATE_ATTEMPT_PURGE_INTERVAL_SECONDS
    raw = os.environ.get("POLYWEB_RATE_ATTEMPT_PURGE_SECONDS")
    try:
        val = d if raw is None else float(raw)
    except ValueError:
        return d
    return max(1.0, min(86_400.0, val)) if math.isfinite(val) else d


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
        iv = rate_attempt_purge_interval_seconds() if interval_seconds is None else interval_seconds
        bad = isinstance(iv, bool) or not isinstance(iv, (int, float))
        if bad or not math.isfinite(iv) or iv <= 0:
            raise ValueError("interval_seconds must be a positive finite number")
        self._repository, self._enabled, self._interval = repository, enabled, float(iv)
        self._clock = clock or (lambda: datetime.now(UTC))

    async def run(self, stop: asyncio.Event) -> None:
        if not self._enabled or self._repository is None:
            return
        while not stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            if stop.is_set():
                return
            try:
                await self._repository.purge_expired_attempts(self._clock())
            except Exception:
                logger.warning("rate attempt purge tick failed", exc_info=True)
