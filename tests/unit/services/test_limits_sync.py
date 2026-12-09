"""Unit tests for installation-wide credential polling delegation."""

import asyncio
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from polyweb.models.provider_limits import SyncResult
from polyweb.services.limits_sync import LimitSyncService


@pytest.mark.asyncio
async def test_credential_sync_takes_precedence_over_provider_adapter() -> None:
    now = datetime.now(UTC)
    adapter = MagicMock()
    adapter.name = "firecrawl"
    delegated = SyncResult(provider="firecrawl", status="synced", observed_at=now)
    credential_sync = AsyncMock(return_value=delegated)
    service = LimitSyncService(
        MagicMock(), MagicMock(), lambda: [adapter], credential_sync=credential_sync
    )

    assert await service.sync_provider("firecrawl", now) == delegated
    credential_sync.assert_awaited_once_with("firecrawl", now)
    adapter.usage_snapshot.assert_not_called()


@pytest.mark.asyncio
async def test_run_returns_immediately_when_disabled_or_without_repository() -> None:
    disabled_repo = MagicMock()
    disabled_repo.next_sync_due = AsyncMock(return_value=[])
    disabled = LimitSyncService(disabled_repo, MagicMock(), lambda: [], enabled=False)
    await disabled.run(asyncio.Event())
    disabled_repo.next_sync_due.assert_not_awaited()

    no_repo = LimitSyncService(None, MagicMock(), lambda: [], enabled=True)
    await no_repo.run(asyncio.Event())


@pytest.mark.asyncio
async def test_run_polls_across_timeouts_and_recovers_from_tick_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    base = datetime(2026, 4, 1, 12, 0, tzinfo=UTC)
    ticks = iter([base, base + timedelta(seconds=60), base + timedelta(seconds=120)])
    stop = asyncio.Event()
    observed_times: list[datetime] = []

    repository = MagicMock()

    async def next_sync_due(now: datetime) -> list[str]:
        observed_times.append(now)
        if len(observed_times) == 1:
            raise RuntimeError("transient db error")
        if len(observed_times) >= 2:
            stop.set()
        return []

    repository.next_sync_due = AsyncMock(side_effect=next_sync_due)
    wait_calls = 0

    async def fake_wait_for(awaitable: Coroutine[Any, Any, bool], *, timeout: float) -> bool:
        nonlocal wait_calls
        wait_calls += 1
        assert timeout == 30
        if wait_calls == 1:
            awaitable.close()
            raise TimeoutError
        return await awaitable

    monkeypatch.setattr("polyweb.services.limits_sync.asyncio.wait_for", fake_wait_for)
    service = LimitSyncService(
        repository,
        MagicMock(),
        lambda: [],
        clock=lambda: next(ticks),
        interval_seconds=30,
    )

    with caplog.at_level("WARNING"):
        await service.run(stop)

    assert observed_times == [base, base + timedelta(seconds=60)]
    assert wait_calls == 2
    assert "limit sync tick failed" in caplog.text
