# Execution Authority, Pool Budget Reservation & Failover Routing

- **Spec:** [`formal/tla/ExecutionBudgetFailover.tla`](ExecutionBudgetFailover.tla) ([`.cfg`](ExecutionBudgetFailover.cfg))
- **Mutant:** [`formal/tla/ExecutionBudgetFailoverMutant.tla`](ExecutionBudgetFailoverMutant.tla) ([`.cfg`](ExecutionBudgetFailoverMutant.cfg))
- **Sync commit:** `47be2ef`
- **TLC result:** `FINDING` — 1 real concurrency bug discovered (`NativeFundsCapRespected`); 5 other invariants verified across **7,922 distinct states** (18,051 generated) in ~10s; mutant **KILLED** on `PoolBudgetAtomicCap` (17 distinct states).

## Covered Code

- `src/polyweb/services/execution.py`: `_single` (lines 1528–1592), `_AttemptSeam._dispatch_current` (lines 2322–2368), `_reserve_current` (lines 2376–2392), `_reserve_budget` (lines 2394–2444), `_record_dispatch` (lines 2483–2498), `release` (lines 2500–2508), `_failover_leg` (lines 2583–2593)
- `src/polyweb/services/execution_capacity.py`: `_BudgetReservation._settle_pool_price` (lines 254–264)
- `src/polyweb/services/execution_authority.py`: `DispatchGrant.finish` (lines 95–108), `_PoolQueue._next_grant` (lines 820–882), `_PoolQueue.complete` (lines 1049–1055), `ExecutionAuthority.ensure_borrowed` (lines 1237–1287), `ExecutionAuthority.record_dispatch` (lines 1399–1444)
- `src/polyweb/persistence/execution_authority.py`: `ExecutionAuthorityRepository.acquire` (lines 257–388), `record_dispatch` (lines 521–570)
- `src/polyweb/services/pool_budget.py`: `reserve_with_window` (lines 97–143), `release` (lines 153–170), `settle_actual` (lines 78–94)
- `src/polyweb/persistence/limit_repository.py`: `reserve_attempt` (lines 837–937), `finalize` (lines 683–744), `release` (lines 746–794), `_native_funds_denial` (lines 2554–2587)
- `src/polyweb/persistence/limit_strict.py`: `_open_reserved_count` (lines 584–634)
- `src/polyweb/services/monitoring.py`: `_CapacityCharger.finalize`, `_release_unsent`, `_resolve` (lines 664–759)

## Statechart

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Granted : Fair queue grants concurrency slot
    Granted --> NativeReserved : Native funds & strict cap reserved (BEGIN IMMEDIATE)
    Granted --> Failed : Native funds denied (slot freed)
    NativeReserved --> BudgetReserved : Atomic pool budget reserved (SQL upsert)
    NativeReserved --> Idle : Pool budget exhausted on Leg 1 (release native & failover)
    NativeReserved --> Failed : Pool budget exhausted on Leg 2 (release native & slot)
    BudgetReserved --> Dispatched : Fenced dispatch recorded under live authority token
    BudgetReserved --> Failed : Authority fenced or deadline passed (refund budget, release native, free slot)
    Dispatched --> Done : Vendor succeeds & finalize debits native funds (BUG if lease expired!)
    Dispatched --> Idle : Vendor fails on Leg 1 (release native, free slot, failover to Leg 2)
    Dispatched --> Failed : Vendor fails on Leg 2 (release native, free slot)
    Done --> [*]
    Failed --> [*]
```

## Invariants & User Harm

| Invariant | Plain-English Promise | User Harm if Broken | Status |
| :--- | :--- | :--- | :--- |
| `PoolBudgetAtomicCap` | Concurrent `pool_budget.reserve_with_window` reservations never exceed `key_pools.budget_limit`. | Vault pool overspends an operator's hard dollar cap under concurrent traffic. | **PASS** (verified across 7,922 states; mutant killed in 17 states) |
| `NoLeakedSlotOnTerminal` | Every completed or failed request releases its `_PoolQueue` concurrency slot, and in-flight count never exceeds `MAX_CONCURRENCY`. | Slots leak after failures/cancellations until the pool silently deadlocks. | **PASS** |
| `FencedAuthorityExclusion` | An execution authority whose lease was superseded by a newer `fencing_token` cannot record a new dispatch. | Split-brain authorities dispatch concurrently and violate shared pool fairness/caps. | **PASS** |
| `NoLeakedBudgetHold` | No terminal request leaves an unrefunded/unsettled `_BudgetReservation` handle behind. | Pool budget silently leaks on aborted/fenced attempts. | **PASS** |
| `NativeFundsCapRespected` | Concurrent requests never overspend `NativePoolRow.remaining` (`nativeOverspend == 0`). | Requests silently exceed remaining provider credits and incur unexpected vendor overage or 402 failures. | **VIOLATED (REAL BUG)** |

## Real Bug Found (TLC Shortest Counterexample)

### Bug 1: Native Funds Lease-Expiry Overspend Race (`src/polyweb/persistence/limit_repository.py:2577`)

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

## Bounds, Assumptions & Non-Goals

- **Bounds:** `Requests = {"r1", "r2"}`, `POOL_BUDGET_CAP = 2`, `REQ_COST = 1`, `NATIVE_CAP = 1`, `MAX_CONCURRENCY = 2`, `LEASE_TICKS = 1`, `MAX_TIME = 2`, up to 2 failover legs and 1 authority takeover.
- **Assumptions:** SQLite `BEGIN IMMEDIATE` and single-statement `INSERT ... ON CONFLICT DO UPDATE` execute atomically (standard SQLite WAL semantics). Vendor calls settle at `actual == reserved` (post-hoc upward vendor price adjustments where `actual > reserved` in `settle_actual` are intentionally out of scope for the pre-send reservation cap).
- **Non-goals:** Deficit Round Robin (DRR) fairness weights across >2 projects, SQLite `SQLITE_BUSY` retry jitter, and multi-URL fanout aggregation are not modeled here.
