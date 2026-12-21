# Circuit Breaker, Resilience & Rate-Limit Window

- **Spec:** [`formal/tla/resilience/CircuitBreakerRateLimit.tla`](CircuitBreakerRateLimit.tla) ([`.cfg`](CircuitBreakerRateLimit.cfg))
- **Mutant:** [`formal/tla/resilience/CircuitBreakerRateLimitMutant.tla`](CircuitBreakerRateLimitMutant.tla) ([`.cfg`](CircuitBreakerRateLimitMutant.cfg))
- **Sync commit:** `47be2ef`
- **TLC result:** `FINDING` — 2 real concurrency/state-machine bugs discovered (`HalfOpenAtMostOneProbe`, `RateLimitRecoversAfterReset`); 4 other invariants verified across **66,438 distinct states** (235,765 generated, under worker symmetry) in ~15s; mutant **KILLED** on `OpenCircuitRejectsDuringCooldown` (2 distinct states).

## Covered Code

- `src/polyweb/infrastructure/resilience.py`: `_CircuitBreaker.begin` (lines 455–470), `finish` (lines 472–493), `release` (lines 495–499), `_close` (lines 532–536), `_open` (lines 538–542), `ResilientRunner.run` (lines 635–658), `_attempt` (lines 673–706), `_dispatch_once` (lines 708–755)
- `src/polyweb/services/rate_limits.py`: `RateLimitService.admit` (lines 83–135), `record_vendor_cooldown` (lines 204–255), `_check_window` (lines 309–354), `_window_capacity` (lines 376–419)
- `src/polyweb/persistence/limit_repository.py`: `_native_rate_denial` (lines 2476–2551)

## Statechart

```mermaid
stateDiagram-v2
    state "Circuit Breaker (_CircuitBreaker)" as CB {
        [*] --> Closed
        Closed --> Closed : Failure count < threshold (or success resets count to 0)
        Closed --> Open : Retryable failures reach threshold (opened_at = now)
        Open --> Open : Requests rejected while now < opened_at + cooldown
        Open --> HalfOpen : Cooldown elapsed & first caller claims probe (probe_in_flight = true)
        HalfOpen --> Closed : Probe succeeds or non-retryable answer (failures = 0)
        HalfOpen --> Open : Probe fails retryably (opened_at = now)
        HalfOpen --> HalfOpen : Stale finish()/finally:release() (probe.generation != _generation) is a no-op
    }

    state "Scoped Vendor 429 Window (RateLimitService)" as RL {
        [*] --> WindowOpen
        WindowOpen --> CooldownRecorded : Vendor 429 stores remaining=0, reset_at=now+retry_after
        CooldownRecorded --> WindowOpen : now >= reset_at ignores expired observation and restores catalog/local capacity
    }
```

## Invariants & User Harm

| Invariant | Plain-English Promise | User Harm if Broken | Status |
| :--- | :--- | :--- | :--- |
| `OpenCircuitRejectsDuringCooldown` | While the circuit is `open` and `now < opened_at + cooldown`, `begin()` never admits a request. | Traffic keeps hammering an unhealthy provider during cooldown instead of failing fast. | **PASS** (verified across 66,438 states; mutant killed in 2 states) |
| `BoundedFailuresWhenClosed` | In `closed` state, `_failures` is always strictly less than `_threshold`. | Circuit fails to trip open once the configured failure threshold is reached. | **PASS** |
| `OpenCircuitStateConsistent` | In `open` state, `_opened_at` is always set and `_failures` is reset to `0`. | Cooldown calculation crashes on `None` or carries stale failures across cycles. | **PASS** |
| `HalfOpenAtMostOneProbe` | At most one concurrent half-open probe is in flight at any time (no thundering herd). | Multiple concurrent probes flood a recovering provider when a prior probe's `finally: release()` clobbers the live probe flag. | **VIOLATED (REAL BUG)** |
| `RateLimitRecoversAfterReset` | After a scoped vendor 429 cooldown's `reset_at` has passed (`now >= reset_at`), `RateLimitService.admit()` and `_native_rate_denial()` stop denying requests based on the expired `remaining=0` observation. | A single vendor 429 permanently bricks that credential or pool with local 429 denials forever until manual database intervention. | **VIOLATED (REAL BUG)** |

## Real Bugs Found (TLC Shortest Counterexamples)

### Bug 4 (FIXED — POLYWEBMCP-75): Half-Open Probe Claim Clobbered by Unfenced `finally: release(probe)` (was `src/polyweb/infrastructure/resilience.py:482-485, 495-499, 658`)

- **Fix:** `_CircuitBreaker.finish()` now returns on a stale generation before touching `_probe_in_flight`, and `release()` clears the claim only when `probe.holds_probe and probe.generation == self._generation`. Regression tests live in `tests/unit/infrastructure/test_resilience_probe_fence.py`, and TLC now verifies `HalfOpenAtMostOneProbe` with zero violations.
- **Rule broken before fix:** `HalfOpenAtMostOneProbe`
- **Root cause:** `_CircuitBreaker.finish()` (`resilience.py:482-485`) sets `self._probe_in_flight = False` before checking `probe.generation == self._generation` and **never clears `probe.holds_probe`**. Then `ResilientRunner.run()`'s `finally:` block (`resilience.py:658`) unconditionally calls `await breaker.release(probe)` (`resilience.py:495-499`), which sets `self._probe_in_flight = False` whenever `probe.holds_probe` is `True` — **without checking `probe.generation == self._generation`**. If a prior half-open probe pauses between `finish()` and `finally: release()` while cooldown elapses and a successor caller starts a new half-open probe, the old probe's `release()` clears the new probe's `_probe_in_flight` flag, admitting a second concurrent half-open probe.
- **Shortest TLC counterexample (13 states):**
  1. `w1` and `w2` begin in `closed` (`BreakerBeginClosed`) and both fail retryably (`BreakerFinishRetryableFail`) -> circuit opens at `now = 0`, `cbGen = 1`.
  2. `TickClock` (`now = 1 >= cbOpenedAt + CB_COOLDOWN`).
  3. `w3` calls `BreakerBeginOpenToHalfOpen` -> `cbState = "half_open"`, `cbGen = 2`, `cbProbeInFlight = TRUE`, `wHoldsProbe[w3] = TRUE`.
  4. `w3` calls `BreakerFinishRetryableFail` -> `cbState = "open"`, `cbGen = 3`, `cbOpenedAt = 1`, `cbProbeInFlight = FALSE`, `wPhase[w3] = "finished_pending_release"`, **`wHoldsProbe[w3]` still `TRUE`**.
  5. `TickClock` (`now = 2 >= cbOpenedAt + CB_COOLDOWN`).
  6. `w1` calls `BreakerBeginOpenToHalfOpen` -> `cbState = "half_open"`, `cbGen = 4`, `cbProbeInFlight = TRUE`, `wAdmittedAsProbe[w1] = TRUE`.
  7. `w3` executes `finally: BreakerFinallyRelease` -> clears **`cbProbeInFlight = FALSE`** even though `wGen[w3] (2) != cbGen (4)`!
  8. `w3` starts a fresh call via `BreakerBeginHalfOpen` -> sees `cbState = "half_open"` and `~cbProbeInFlight`, and is admitted as a **second concurrent probe** alongside `w1` (`ActiveProbes = 2 > 1`).

### Bug 5 (FIXED — POLYWEBMCP-73): Scoped Vendor 429 Cooldown Permanently Bricks Credential/Pool After `reset_at`

- **Fix:** `_window_capacity` (`src/polyweb/services/rate_limits.py`) and `_native_rate_denial` / `list_window_observations` (`src/polyweb/persistence/limit_repository.py`) now ignore expired vendor cooldown observations once `reset_at <= now` while continuing to deny locally while `now < reset_at`. TLC now verifies both `RateLimitRecoversAfterReset` and `RateLimitDeniesDuringCooldown` with zero violations.
- **Rule broken before fix:** `RateLimitRecoversAfterReset`
- **Root cause:** When a credential- or pool-scoped attempt receives a vendor HTTP 429, `RateLimitService.record_vendor_cooldown` (`rate_limits.py:236-253`) persists a `RateWindowObservationRow` with `remaining = Decimal("0")` and `reset_at = attempted_at + timedelta(seconds=retry_after_seconds)`. When subsequent requests call `RateLimitService.admit()` -> `_window_capacity()` (`rate_limits.py:394-408`) or `LimitRepository._native_rate_denial()` (`limit_repository.py:2501-2535`), neither function checks whether `observation.reset_at <= now`. Both unconditionally compute `available = _floored(0 - used) = 0 < 1` and deny every future request locally with HTTP 429 forever — preventing any new vendor request from ever updating the observation.
- **Shortest TLC counterexample (4 states):**
  1. Initial state: `now = 0`, `rlObsActive = FALSE`.
  2. `RecordVendor429Cooldown` -> persists `rlObsRemaining = 0`, `rlObsResetAt = 1`.
  3. `TickClock` -> `now = 1 >= rlObsResetAt` (cooldown has elapsed).
  4. `RateLimitAdmitCheck` -> `_window_capacity` / `_native_rate_denial` ignores `rlObsResetAt <= now`, reads `rlObsRemaining = 0 < 1`, and denies the request (`rlDeniedAfterReset = TRUE`).

## Bounds, Assumptions & Non-Goals

- **Bounds:** `Workers = {w1, w2, w3}` (with `SYMMETRY WorkerPerms`), `THRESHOLD = 2`, `CB_COOLDOWN = 1`, `RL_COOLDOWN = 1`, `MAX_CALLS = 2` calls per worker, `MAX_TIME = 2`.
- **Assumptions:** `async with self._lock` in `_CircuitBreaker` serializes `begin`, `finish`, and `release`. `ResilientRunner.run` always reaches its `finally: breaker.release(probe)` after `finish()` via `_await_uninterruptibly`.
- **Non-goals:** Exponential backoff jitter math (`_backoff_delay`), `Retry-After` HTTP-date parsing (`_retry_after_seconds`), and `RetryBudget` cross-layer sharing are not modeled here.
