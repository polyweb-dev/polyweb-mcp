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


async def test_singleflight_runs_distinct_keys_concurrently() -> None:
    coalescer = SingleFlightCoalescer()
    entered: set[str] = set()
    both_entered = asyncio.Event()

    async def work(label: str) -> str:
        entered.add(label)
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=1.0)
        return f"val:{label}"

    (r1, c1), (r2, c2) = await asyncio.gather(
        coalescer.do("key-a", lambda: work("a")),
        coalescer.do("key-b", lambda: work("b")),
    )
    assert (r1, c1) == ("val:a", False)
    assert (r2, c2) == ("val:b", False)


async def test_singleflight_follower_cancel_does_not_cancel_leader() -> None:
    coalescer = SingleFlightCoalescer()
    started = asyncio.Event()
    release = asyncio.Event()
    leader_cancelled = False

    async def work() -> str:
        nonlocal leader_cancelled
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            leader_cancelled = True
            raise
        return "leader-ok"

    leader = asyncio.create_task(coalescer.do("k-follower-cancel", work))
    await started.wait()
    follower = asyncio.create_task(coalescer.do("k-follower-cancel", work))
    await asyncio.sleep(0)

    follower.cancel()
    with pytest.raises(asyncio.CancelledError):
        await follower

    release.set()
    result, coalesced = await leader
    assert leader_cancelled is False
    assert (result, coalesced) == ("leader-ok", False)


async def test_singleflight_keeps_flight_running_when_leader_cancels_with_follower() -> None:
    coalescer = SingleFlightCoalescer()
    started = asyncio.Event()
    release = asyncio.Event()

    async def work() -> str:
        started.set()
        await release.wait()
        return "ok"

    leader = asyncio.create_task(coalescer.do("k2", work))
    await started.wait()
    follower = asyncio.create_task(coalescer.do("k2", work))
    await asyncio.sleep(0)

    leader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leader

    release.set()
    result, coalesced = await follower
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

    # Slot must be freed after cancellation drain so next caller starts fresh.
    async def fresh() -> str:
        return "fresh"

    val, coalesced = await coalescer.do("k3", fresh)
    assert (val, coalesced) == ("fresh", False)


async def test_singleflight_internal_flight_cancellation_wakes_all_waiters_and_frees_slot() -> None:
    coalescer = SingleFlightCoalescer()
    started = asyncio.Event()
    release = asyncio.Event()

    async def cancelled_work() -> str:
        started.set()
        await release.wait()
        raise asyncio.CancelledError

    t1 = asyncio.create_task(coalescer.do("k-internal-cancel", cancelled_work))
    await started.wait()
    t2 = asyncio.create_task(coalescer.do("k-internal-cancel", cancelled_work))
    await asyncio.sleep(0)
    release.set()

    results = await asyncio.gather(t1, t2, return_exceptions=True)
    assert all(isinstance(r, asyncio.CancelledError) for r in results)

    async def recover() -> str:
        return "after-cancel"

    val, coalesced = await coalescer.do("k-internal-cancel", recover)
    assert (val, coalesced) == ("after-cancel", False)


async def test_singleflight_propagates_errors_and_allows_subsequent_execution() -> None:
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
    assert (val, coalesced) == ("recovered", False)


async def test_singleflight_sequential_calls_execute_independently() -> None:
    coalescer = SingleFlightCoalescer()
    calls = 0

    async def work() -> int:
        nonlocal calls
        calls += 1
        return calls

    first = await coalescer.do("k-seq", work)
    second = await coalescer.do("k-seq", work)
    assert first == (1, False)
    assert second == (2, False)


async def test_singleflight_does_not_join_completed_flight_before_done_callback() -> None:
    coalescer = SingleFlightCoalescer()
    started_first = asyncio.Event()
    started_second = asyncio.Event()
    release_second = asyncio.Event()
    first_gate: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    second_calls = 0

    async def first_work() -> str:
        started_first.set()
        await first_gate
        return "first"

    async def second_work() -> str:
        nonlocal second_calls
        second_calls += 1
        started_second.set()
        await release_second.wait()
        return "second"

    leader1 = asyncio.create_task(coalescer.do("k-race", first_work))
    await started_first.wait()

    # Queue first_work's completion ahead of leader2 on the same loop tick so
    # leader2 runs after flight1.task is done() but before its done callback.
    first_gate.set_result(None)
    leader2 = asyncio.create_task(coalescer.do("k-race", second_work))
    await started_second.wait()

    # After flight1's done callback runs, flight2 must still occupy the slot so
    # follower2 coalesces onto flight2 rather than starting a third execution.
    follower2 = asyncio.create_task(coalescer.do("k-race", second_work))
    await asyncio.sleep(0)
    release_second.set()

    assert await leader1 == ("first", False)
    assert await leader2 == ("second", False)
    assert await follower2 == ("second", True)
    assert second_calls == 1


async def test_singleflight_both_waiters_cancelling_drains_flight_once_last_leaves() -> None:
    coalescer = SingleFlightCoalescer()
    started = asyncio.Event()
    cleanup_done = asyncio.Event()

    async def work() -> str:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.01)
            cleanup_done.set()
            raise
        return "never"

    t1 = asyncio.create_task(coalescer.do("k-both-cancel", work))
    await started.wait()
    t2 = asyncio.create_task(coalescer.do("k-both-cancel", work))
    await asyncio.sleep(0)

    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1
    assert cleanup_done.is_set() is False

    t2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t2
    assert cleanup_done.is_set() is True


async def test_singleflight_aclose_cancels_and_drains_active_flights_and_handles_idle() -> None:
    coalescer = SingleFlightCoalescer()
    # Idle aclose must be a clean no-op.
    await coalescer.aclose()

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


async def test_singleflight_aclose_drains_flight_started_during_cleanup() -> None:
    coalescer = SingleFlightCoalescer()
    w1_started = asyncio.Event()
    w1_in_cleanup = asyncio.Event()
    release_w1_cleanup = asyncio.Event()
    w2_started = asyncio.Event()
    w1_cleaned = False
    w2_cleaned = False

    async def work1() -> str:
        nonlocal w1_cleaned
        w1_started.set()
        try:
            await asyncio.sleep(30)
        finally:
            w1_in_cleanup.set()
            await release_w1_cleanup.wait()
            w1_cleaned = True
        return "never"

    async def work2() -> str:
        nonlocal w2_cleaned
        w2_started.set()
        try:
            await asyncio.sleep(30)
        finally:
            w2_cleaned = True
        return "never"

    w1 = asyncio.create_task(coalescer.do("k-close-1", work1))
    await w1_started.wait()

    close_task = asyncio.create_task(coalescer.aclose())
    await w1_in_cleanup.wait()

    # Launch a new flight while aclose() is suspended awaiting w1's cleanup.
    w2 = asyncio.create_task(coalescer.do("k-close-2", work2))
    await w2_started.wait()
    release_w1_cleanup.set()

    await asyncio.wait_for(close_task, timeout=1.0)
    assert w1_cleaned is True
    assert w2_cleaned is True
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(w1, timeout=0.5)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(w2, timeout=0.5)

    # Coalescer remains usable after drain.
    async def after_close() -> str:
        return "ok-after-close"

    assert await coalescer.do("k-after-close", after_close) == ("ok-after-close", False)
