"""Unit tests for the scheduled expired rate-attempt purge service."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from polyweb.services.rate_attempt_purge import (
    DEFAULT_RATE_ATTEMPT_PURGE_INTERVAL_SECONDS,
    RateAttemptPurgeService,
    rate_attempt_purge_interval_seconds,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, DEFAULT_RATE_ATTEMPT_PURGE_INTERVAL_SECONDS),
        ("0.1", 1.0),
        ("120", 120.0),
        ("999999", 86_400.0),
        ("not-a-number", DEFAULT_RATE_ATTEMPT_PURGE_INTERVAL_SECONDS),
        ("inf", DEFAULT_RATE_ATTEMPT_PURGE_INTERVAL_SECONDS),
    ],
)
def test_purge_interval_env_parsing_and_validation(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float
) -> None:
    if raw is None:
        monkeypatch.delenv("POLYWEB_RATE_ATTEMPT_PURGE_SECONDS", raising=False)
    else:
        monkeypatch.setenv("POLYWEB_RATE_ATTEMPT_PURGE_SECONDS", raw)
    assert rate_attempt_purge_interval_seconds() == expected
    for bad in (0, -5, True, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="positive finite"):
            RateAttemptPurgeService(None, interval_seconds=bad)  # ty: ignore[invalid-argument-type]


async def test_purge_service_run_waits_recovers_from_errors_and_stops(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    disabled_repo = MagicMock()
    disabled_repo.purge_expired_attempts = AsyncMock(return_value=0)
    await RateAttemptPurgeService(disabled_repo, enabled=False).run(asyncio.Event())
    await RateAttemptPurgeService(None, enabled=True).run(asyncio.Event())
    disabled_repo.purge_expired_attempts.assert_not_awaited()

    base = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    ticks = iter([base, base + timedelta(seconds=60)])
    stop = asyncio.Event()
    observed: list[datetime] = []

    async def purge(now: datetime) -> int:
        observed.append(now)
        if len(observed) == 1:
            raise RuntimeError("transient sqlite busy")
        stop.set()
        return 3

    repo = MagicMock()
    repo.purge_expired_attempts = AsyncMock(side_effect=purge)
    waits = 0

    async def fake_wait_for(awaitable: Coroutine[Any, Any, bool], *, timeout: float) -> bool:
        nonlocal waits
        waits += 1
        assert timeout == 15.0
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr("polyweb.services.rate_attempt_purge.asyncio.wait_for", fake_wait_for)
    service = RateAttemptPurgeService(repo, clock=lambda: next(ticks), interval_seconds=15.0)
    with caplog.at_level("WARNING"):
        await service.run(stop)

    assert observed == [base, base + timedelta(seconds=60)]
    assert waits == 2
    assert "rate attempt purge tick failed" in caplog.text
