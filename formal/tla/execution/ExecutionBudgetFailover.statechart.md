# Execution Authority, Pool Budget Reservation & Failover Routing

- **Spec:** [`formal/tla/execution/ExecutionBudgetFailover.tla`](ExecutionBudgetFailover.tla) ([`.cfg`](ExecutionBudgetFailover.cfg))
- **Mutants:** [`formal/tla/execution/ExecutionBudgetFailoverMutant.tla`](ExecutionBudgetFailoverMutant.tla) ([`.cfg`](ExecutionBudgetFailoverMutant.cfg)), [`formal/tla/execution/ExecutionBudgetFailoverCancelMutant.tla`](ExecutionBudgetFailoverCancelMutant.tla) ([`.cfg`](ExecutionBudgetFailoverCancelMutant.cfg)), [`formal/tla/execution/ExecutionBudgetFailoverCacheMutant.tla`](ExecutionBudgetFailoverCacheMutant.tla) ([`.cfg`](ExecutionBudgetFailoverCacheMutant.cfg))
- **Sync commit:** `47be2ef` (extended with pre-admission cache wiring at `78a3960`)
- **TLC result:** `PASS` — all 9 invariants (`TypeOK`, `PoolBudgetAtomicCap`, `NoLeakedSlotOnTerminal`, `FencedAuthorityExclusion`, `NoLeakedBudgetHold`, `NativeFundsCapRespected`, `NoLeakedCapacityOnCancel`, `NoCacheHitOnInactiveOrRevoked`, `CacheHitZeroCapacityCost`) verified across **70,252 distinct states** (228,688 generated) in ~1.7s (Woodpecker `formal-tla` #1328) with zero violations (covering pre-admission cache hits, the unbilled vendor 4xx refusal that refunds the pool budget hold while 5xx/408/transport failures keep it, the atomic `pre_dispatch_sync` fast path with commit/observe/cancel split, and the multi-step fallback path); mutants **KILLED** (`ExecutionBudgetFailoverMutant` on `PoolBudgetAtomicCap` in 17 distinct states; `ExecutionBudgetFailoverCancelMutant` on `NoLeakedCapacityOnCancel` in 20 distinct states; `ExecutionBudgetFailoverCacheMutant` on `CacheHitZeroCapacityCost` in 2 distinct states). `NativeFundsCapRespected` was previously violated at `47be2ef` and is fixed by POLYWEBMCP-74 (see below).

## Covered Code

- `src/polyweb/services/execution.py`: `_single` (lines 1528–1592), `_AttemptSeam._dispatch_current` (lines 2322–2368), `_reserve_current` (lines 2376–2392), `_reserve_budget` (lines 2394–2444), `_record_dispatch` (lines 2483–2498), `release` (lines 2500–2508), `_failover_leg` (lines 2583–2593)
- `src/polyweb/services/execution_capacity.py`: `_BudgetReservation._settle_pool_price` (lines 289–299), `try_fast_dispatch` / `_cleanup_cancelled_fast_dispatch` (shielded `write_tx` + post-commit cancellation release)
- `src/polyweb/services/execution_authority.py`: `DispatchGrant.finish` (lines 95–108), `_PoolQueue._next_grant` (lines 820–882), `_PoolQueue.complete` (lines 1049–1055), `ExecutionAuthority.ensure_borrowed` (lines 1237–1287), `ExecutionAuthority.record_dispatch` (lines 1399–1444)
- `src/polyweb/persistence/execution_authority.py`: `ExecutionAuthorityRepository.acquire` (lines 257–388), `record_dispatch` (lines 521–570)
- `src/polyweb/services/pool_budget.py`: `reserve_with_window` (lines 97–143), `release` (lines 153–170), `settle_actual` (lines 78–94)
- `src/polyweb/persistence/limit_repository.py`: `reserve_attempt` (lines 837–937), `finalize` (lines 683–744), `release` (lines 746–794), `_native_funds_denial` (lines 2554–2590)
- `src/polyweb/persistence/limit_strict.py`: `_open_reserved_count` (lines 584–634)
- `src/polyweb/persistence/fast_capacity.py`: `pre_dispatch_sync` (unified single-transaction live check + native/strict admission + pool budget reservation + fenced dispatch), `settle_success_sync` (unified single-transaction debit finalization + budget settlement + dispatch resolution + savepoint-isolated telemetry)
- `src/polyweb/services/monitoring.py`: `_CapacityCharger.finalize`, `_release_unsent`, `_resolve` (lines 621–715)
- `src/polyweb/services/execution_cache.py`: `run_cached_search`, `run_cached_fetch`, `_prepare_cache_dispatch` (pre-admission live usability gate and zero-capacity warm cache hits)

## Statechart

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> CacheHit : Warm L1/L3 cache hit after live binding check (zero budget/slot cost)
    Idle --> Failed : Binding inactive/revoked pre-admission or on failover
    Idle --> Granted : Cache miss; fair queue grants concurrency slot
    Granted --> NativeReserved : Fallback path: native funds & strict cap reserved
    Granted --> FastCommitted : Fast path: writer thread commits pre_dispatch_sync atomically
    FastCommitted --> Dispatched : Uncancelled caller observes committed outcome
    FastCommitted --> Cancelled : Caller cancelled between commit and observe (shielded release + dispatch failed + slot freed)
    Granted --> Idle : Fast path: pool budget exhausted on Leg 1 (tx rolled back, failover)
    Granted --> Failed : Native denied, or fast path fenced/expired/exhausted on Leg 2 (slot freed)
    NativeReserved --> BudgetReserved : Atomic pool budget reserved (SQL upsert)
    NativeReserved --> Idle : Pool budget exhausted on Leg 1 (release native & failover)
    NativeReserved --> Failed : Pool budget exhausted on Leg 2 (release native & slot)
    BudgetReserved --> Dispatched : Fenced dispatch recorded under live authority token
    BudgetReserved --> Failed : Authority fenced or deadline passed (refund budget, release native, free slot)
    Dispatched --> Done : Vendor succeeds & finalize debits native funds (hold kept even past lease)
    Dispatched --> Idle : Vendor fails on Leg 1 (release native, free slot, failover to Leg 2; refund pool budget if the vendor's 4xx refusal is unbilled)
    Dispatched --> Failed : Vendor fails on Leg 2 (release native, free slot; refund pool budget if the vendor's 4xx refusal is unbilled)
    CacheHit --> [*]
    Done --> [*]
    Failed --> [*]
    Cancelled --> [*]
```

## Invariants & User Harm

| Invariant | Plain-English Promise | User Harm if Broken | Status |
| :--- | :--- | :--- | :--- |
| `PoolBudgetAtomicCap` | Concurrent `pool_budget.reserve_with_window` reservations never exceed `key_pools.budget_limit`. | Vault pool overspends an operator's hard dollar cap under concurrent traffic. | **PASS** (verified across 70,252 states; mutant killed in 17 states) |
| `NoLeakedSlotOnTerminal` | Every completed, failed, or cancelled request releases its `_PoolQueue` concurrency slot, and in-flight count never exceeds `MAX_CONCURRENCY`. | Slots leak after failures/cancellations until the pool silently deadlocks. | **PASS** |
| `FencedAuthorityExclusion` | An execution authority whose lease was superseded by a newer `fencing_token` cannot record a new dispatch. | Split-brain authorities dispatch concurrently and violate shared pool fairness/caps. | **PASS** |
| `NoLeakedBudgetHold` | No terminal request leaves an unrefunded/unsettled `_BudgetReservation` handle behind. | Pool budget silently leaks on aborted/fenced/cancelled attempts. | **PASS** |
| `NativeFundsCapRespected` | Concurrent requests never overspend `NativePoolRow.remaining` (`nativeOverspend == 0`). | Requests silently exceed remaining provider credits and incur unexpected vendor overage or 402 failures. | **PASS** (fixed by POLYWEBMCP-74; was VIOLATED at `47be2ef`) |
| `NoLeakedCapacityOnCancel` | A caller cancelled after `pre_dispatch_sync` commits on the SQLite writer thread releases its admission, pool budget hold, open authority dispatch, and concurrency slot. | Cancelled requests under SQLite write contention leak strict concurrency, native holds, budget spend, and open dispatches forever. | **PASS** (`ExecutionBudgetFailoverCancelMutant` killed in 20 states) |
| `NoCacheHitOnInactiveOrRevoked` | Pre-admission usability check never serves a warm cache hit when the pool is paused/invalid, OAuth disconnected, secret tombstoned, or pinned binding disabled. | Revoked or paused bindings silently keep serving cache hits instead of failing closed. | **PASS** |
| `CacheHitZeroCapacityCost` | Pre-admission cache hits incur zero `LimitRepository` reservations/debits, zero `pool_budget` spend, and zero `ExecutionAuthority` concurrency slot holds. | Cache hits silently burn provider credits, pool budget, or concurrency slots. | **PASS** (`ExecutionBudgetFailoverCacheMutant` killed in 2 states) |

## Fixed Bug (TLC Shortest Counterexample at `47be2ef`)

### Bug 1 (FIXED, POLYWEBMCP-74): Native Funds Lease-Expiry Overspend Race (`src/polyweb/persistence/limit_repository.py:2577` at `47be2ef`)

- **Rule broken:** `NativeFundsCapRespected`
- **Root cause:** In `_native_funds_denial` (`limit_repository.py:2572-2585`), active native reservations are filtered with `LimitAdmissionRow.expires_at > _timestamp(admission.created_at)`. Unlike `_open_reserved_count` (`limit_strict.py:584-634`), which explicitly retains unsettled rows past expiry, `_native_funds_denial` drops any still-in-flight `reserved` row once `DEFAULT_ATTEMPT_LEASE_SECONDS` (300s) elapses. Meanwhile `LimitRepository.finalize` (`limit_repository.py:693`) checks only `row.state == "reserved"` and debits the pool even after `expires_at`.
- **Shortest TLC counterexample (12 states):**
  1. Initial state: `nativeRemaining = 1`, `poolSpent = 0`, `now = 0`.
  2. `r2` acquires fair-queue grant (`AcquireGrant`), reserves 1 native credit (`ReserveNativeOk`, `admExpiresAt[r2] = 1`), reserves pool budget (`ReservePoolBudgetOk`), and records dispatch (`RecordDispatchOk` — slow vendor call in flight).
  3. `r1` acquires fair-queue grant (`AcquireGrant`).
  4. Clock advances past `r2`'s admission lease (`TickClock`, `now = 1 >= admExpiresAt[r2]`).
  5. `r1` calls `reserve_attempt` (`ReserveNativeOk`): `_native_funds_denial` excludes `r2` because `admExpiresAt[r2] <= now`, sees `1 - 0 - 1 >= 0`, and **admits `r1`**.
  6. `r1` reserves pool budget (`ReservePoolBudgetOk`) and dispatches to the vendor (`RecordDispatchOk`).
  7. Both `r2` and `r1` complete (`VendorSuccess` x2) and call `finalize()`: `r2` debits `nativeRemaining` from 1 to 0; `r1` clamps at 0 with **`nativeOverspend = 1`**.
- **Fix:** `_native_funds_denial` (`limit_repository.py:2576-2584`) no longer filters on `expires_at`; every pool admission still in `state == "reserved"` holds its `reserved_native_text` until `finalize()` or `release()` moves it out of `reserved`, matching the `_strict_capacity_check` rule that an expired-but-unsettled row cannot prove the upstream call never happened. `ActiveNativeReservedExcluding` in the model now counts every `reserved` row, and TLC verifies `NativeFundsCapRespected` across the full state space.
- **Regression test:** `tests/integration/persistence/test_native_funds_lease.py` replays the trace on real SQLite: A reserved at `t`, B denied with 402 at `t+301s` while A is still reserved, A finalized late (`True`, balance `0`), duplicate finalize `False` with no double debit; an explicit `release(A)` does free the balance for a new request.

## Bounds, Assumptions & Non-Goals

- **Bounds:** `Requests = {"r1", "r2"}`, `POOL_BUDGET_CAP = 2`, `REQ_COST = 1`, `NATIVE_CAP = 1`, `MAX_CONCURRENCY = 2`, `LEASE_TICKS = 1`, `MAX_TIME = 2`, up to 2 failover legs and 1 authority takeover.
- **Assumptions:** SQLite `BEGIN IMMEDIATE` and single-statement `INSERT ... ON CONFLICT DO UPDATE` execute atomically (standard SQLite WAL semantics). Vendor calls settle at `actual == reserved` (post-hoc upward vendor price adjustments where `actual > reserved` in `settle_actual` are intentionally out of scope for the pre-send reservation cap). `CacheHitVerified` atomically couples `bindingUsable` with the cache lookup (abstracting the sub-millisecond window between `verify_pre_admission_usability` and `guarded_lookup`), and `NoCacheHitOnInactiveOrRevoked` relies on the `staleCacheHit` ghost flag without a dedicated mutant (unlike `CacheHitZeroCapacityCost`, whose mutant `ExecutionBudgetFailoverCacheMutant` is killed in 2 distinct states).
- **Non-goals:** Deficit Round Robin (DRR) fairness weights across >2 projects, SQLite `SQLITE_BUSY` retry jitter, and multi-URL fanout aggregation are not modeled here.
