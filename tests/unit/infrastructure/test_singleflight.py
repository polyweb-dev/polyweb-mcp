"""Unit tests for the async SingleFlightCoalescer."""

from __future__ import annotations

import asyncio

import pytest

from polyweb.infrastructure.singleflight import SingleFlightCoalescer


async def test_singleflight_coalesces_concurrent_identical_keys() -> None:
    coalescer = SingleFlightCoalescer()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def work() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "shared-value"

    t1 = asyncio.create_task(coalescer.do("k1", work))
    await started.wait()
    t2 = asyncio.create_task(coalescer.do("k1", work))
    t3 = asyncio.create_task(coalescer.do("k1", work))
    await asyncio.sleep(0)
    release.set()

    r1, c1 = await t1
    r2, c2 = await t2
    r3, c3 = await t3
    assert calls == 1
    assert (r1, r2, r3) == ("shared-value", "shared-value", "shared-value")
    assert (c1, c2, c3) == (False, True, True)


async def test_singleflight_keeps_leader_running_when_one_waiter_cancels() -> None:
    coalescer = SingleFlightCoalescer()
    started = asyncio.Event()
    release = asyncio.Event()

    async def work() -> str:
        started.set()
        await release.wait()
        return "ok"

    t1 = asyncio.create_task(coalescer.do("k2", work))
    await started.wait()
    t2 = asyncio.create_task(coalescer.do("k2", work))
    await asyncio.sleep(0)

    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1

    release.set()
    result, coalesced = await t2
    assert result == "ok"
    assert coalesced is True


async def test_singleflight_drains_shielded_cleanup_when_all_waiters_cancel() -> None:
    coalescer = SingleFlightCoalescer()
    started = asyncio.Event()
    cleanup_done = asyncio.Event()

    async def work() -> str:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            # Simulate shielded capacity release that must finish before exit.
            await asyncio.sleep(0.02)
            cleanup_done.set()
            raise
        return "never"

    t1 = asyncio.create_task(coalescer.do("k3", work))
    await started.wait()
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1
    assert cleanup_done.is_set() is True


async def test_singleflight_aclose_cancels_and_drains_active_flights() -> None:
    coalescer = SingleFlightCoalescer()
    started = asyncio.Event()
    cleaned_up = False

    async def work() -> str:
        nonlocal cleaned_up
        started.set()
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.01)
            cleaned_up = True
        return "never"

    waiter = asyncio.create_task(coalescer.do("k-close", work))
    await started.wait()
    await coalescer.aclose()
    assert cleaned_up is True
    with pytest.raises(asyncio.CancelledError):
        await waiter


async def test_singleflight_propagates_errors_and_never_joins_done_flight() -> None:
    coalescer = SingleFlightCoalescer()
    calls = 0

    async def fail() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        raise ValueError("upstream boom")

    results = await asyncio.gather(
        coalescer.do("k4", fail),
        coalescer.do("k4", fail),
        return_exceptions=True,
    )
    assert calls == 1
    assert all(isinstance(r, ValueError) for r in results)

    async def succeed() -> str:
        return "recovered"

    val, coalesced = await coalescer.do("k4", succeed)
    assert val == "recovered"
    assert coalesced is False
