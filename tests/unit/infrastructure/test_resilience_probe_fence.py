"""Generation fencing of the half-open circuit-breaker probe claim (POLYWEBMCP-75).

These tests drive ``_CircuitBreaker`` directly with a deterministic clock so
each interleaving from the TLA+ counterexample in
``formal/tla/resilience/CircuitBreakerRateLimit.statechart.md`` is reproduced step by
step, without scheduling races.
"""

import pytest

from polyweb.infrastructure.resilience import CircuitOpenError, _CircuitBreaker

COOLDOWN = 10.0


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def _no_sleep(_delay: float) -> None:
    return None


async def _open_breaker() -> tuple[_CircuitBreaker, _Clock]:
    """Return a breaker that has just opened (threshold 1) at t=0."""
    clock = _Clock()
    breaker = _CircuitBreaker("p", threshold=1, cooldown=COOLDOWN, clock=clock, sleeper=_no_sleep)
    first = await breaker.begin()
    await breaker.finish(first, success=False, retryable=True)
    with pytest.raises(CircuitOpenError):
        await breaker.begin()
    return breaker, clock


async def test_late_release_of_failed_probe_does_not_admit_second_probe() -> None:
    """The 13-state TLC counterexample for HalfOpenAtMostOneProbe."""
    breaker, clock = await _open_breaker()

    clock.now += COOLDOWN
    probe_a = await breaker.begin()  # worker A: half-open probe, generation N
    assert probe_a.holds_probe

    # A's probe fails: the breaker re-opens (generation N+1); A's
    # ``finally: release(probe_a)`` has not run yet.
    await breaker.finish(probe_a, success=False, retryable=True)

    clock.now += COOLDOWN
    probe_b = await breaker.begin()  # worker B: successor probe, generation N+2
    assert probe_b.holds_probe
    assert probe_b.generation > probe_a.generation

    await breaker.release(probe_a)  # A's delayed finally runs while B is live

    with pytest.raises(CircuitOpenError):
        await breaker.begin()  # worker C must not become a second probe


async def test_stale_finish_does_not_clear_successor_probe_claim() -> None:
    breaker, clock = await _open_breaker()

    clock.now += COOLDOWN
    probe_a = await breaker.begin()
    await breaker.finish(probe_a, success=False, retryable=True)  # re-opens

    clock.now += COOLDOWN
    probe_b = await breaker.begin()
    assert probe_b.holds_probe

    # A replayed/late finish from the old generation must be a no-op.
    await breaker.finish(probe_a, success=False, retryable=True)
    with pytest.raises(CircuitOpenError):
        await breaker.begin()

    # B's own outcome still governs the breaker.
    await breaker.finish(probe_b, success=True, retryable=True)
    await breaker.release(probe_b)
    assert not (await breaker.begin()).holds_probe  # closed


async def test_release_without_finish_frees_live_probe_claim() -> None:
    """An abort before ``finish`` (same generation) still releases the claim."""
    breaker, clock = await _open_breaker()

    clock.now += COOLDOWN
    probe_a = await breaker.begin()
    with pytest.raises(CircuitOpenError):
        await breaker.begin()  # claim is held

    await breaker.release(probe_a)  # finally after cancellation/exception

    probe_b = await breaker.begin()  # a later caller can now probe
    assert probe_b.holds_probe
    assert probe_b.generation == probe_a.generation


async def test_release_after_successful_probe_is_noop() -> None:
    breaker, clock = await _open_breaker()

    clock.now += COOLDOWN
    probe_a = await breaker.begin()
    await breaker.finish(probe_a, success=True, retryable=True)  # closes
    await breaker.release(probe_a)

    closed = await breaker.begin()
    assert not closed.holds_probe
