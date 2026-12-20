# Strict Multi-Dispatch Reservation & Unsent Release

- **Spec:** [`formal/tla/execution/StrictDispatchRelease.tla`](StrictDispatchRelease.tla) ([`.cfg`](StrictDispatchRelease.cfg))
- **Mutants:** [`formal/tla/execution/StrictDispatchReleaseMutant.tla`](StrictDispatchReleaseMutant.tla) ([`.cfg`](StrictDispatchReleaseMutant.cfg)), [`formal/tla/execution/StrictDispatchReleasePurgeMutant.tla`](StrictDispatchReleasePurgeMutant.tla) ([`.cfg`](StrictDispatchReleasePurgeMutant.cfg)), [`formal/tla/execution/StrictDispatchReleaseWindowMutant.tla`](StrictDispatchReleaseWindowMutant.tla) ([`.cfg`](StrictDispatchReleaseWindowMutant.cfg))
- **TLC result:** `PASS` — all 8 invariants (`TypeOK`, `SentDebitsSurvive`, `UnsentReleasedRowsVanish`, `ReleasedAdmissionImpliesNoSentDispatch`, `ConcurrencyHoldExact`, `WindowCountsOnlySentDebits`, `ReservedParentRowSurvivesPurge`, `PurgeRespectsActiveWindow`) verified across **7,163 distinct states** (30,140 generated) with zero violations; all 3 mutants **KILLED**.

## Covered Code

- `src/polyweb/persistence/limit_repository.py`: `LimitRepository.reserve_strict`, `charge_strict_dispatch`, `complete_dispatch`, `release_strict` (`_release_strict_child`, `_release_strict_parent`), `settle_strict`, `purge_expired_attempts`
- `src/polyweb/persistence/limit_purge.py`: `purge_expired_rate_attempts` (active-window and reserved-admission guards)
- `src/polyweb/persistence/limit_strict.py`: `StrictReservation` (`dispatch_id`, `release_dispatch`), `_open_reserved_count`, `_durable_dispatch_templates`
- `src/polyweb/services/monitoring.py`: `_CapacityCharger.end`, `_release_unsent`, `finalize`, `_finalize_group`, `_finalize_started`

## Statechart

```mermaid
stateDiagram-v2
    [*] --> ReservedUnsent : reserve_strict (parent d0 row at t0)
    ReservedUnsent --> Released : release_strict(dispatch_id=None) [no sent/child]
    ReservedUnsent --> SentInFlight : StartDispatch(d0)
    ReservedUnsent --> ReservedUnsent : WidenWindow [activeWindow WINDOW -> WINDOW+1; PurgeExpired blocked]
    SentInFlight --> RetryableCompleted : complete_dispatch (dispatch_completed=true, activeChild=0)
    SentInFlight --> UncertainOpen : TransportUncertain (dispatch_completed=false)
    SentInFlight --> Succeeded : VendorSucceed
    RetryableCompleted --> ChildUnsent : charge_strict_dispatch (monotonic #d<n> at t, priorCompleted=true)
    UncertainOpen --> ChildUnsent : charge_strict_dispatch (monotonic #d<n> at t, priorCompleted=false)
    ChildUnsent --> RetryableCompleted : release_strict(dispatch_id=#d<n>) [priorCompleted=true; deletes only #d<n>]
    ChildUnsent --> UncertainOpen : release_strict(dispatch_id=#d<n>) [priorCompleted=false; deletes only #d<n>]
    ChildUnsent --> SentInFlight : StartDispatch(#d<n>)
    RetryableCompleted --> FinalizedFailed : settle_strict(failed) [all sent rows kept]
    UncertainOpen --> FinalizedUncertain : settle_strict(uncertain) [concurrency held, sent rows kept]
    Succeeded --> FinalizedCompleted : settle_strict(completed) [all sent rows kept]
    FinalizedFailed --> FinalizedFailed : WidenWindow / PurgeExpired [age >= max(WINDOW, activeWindow)]
    FinalizedUncertain --> FinalizedUncertain : WidenWindow / PurgeExpired [age >= max(WINDOW, activeWindow)]
    FinalizedCompleted --> FinalizedCompleted : WidenWindow / PurgeExpired [age >= max(WINDOW, activeWindow)]
    Released --> [*]
    FinalizedFailed --> [*]
    FinalizedUncertain --> [*]
    FinalizedCompleted --> [*]
```

## Invariants & User Harm

| Invariant | Plain-English Promise | User Harm if Broken | Status |
| :--- | :--- | :--- | :--- |
| `SentDebitsSurvive` | Every dispatch that started upstream I/O (sent or uncertain) retains its original `RateAttemptRow`. | Releasing a later unsent retry erases real upstream consumption from the rate window. | **PASS** (mutant killed in 72 distinct states) |
| `UnsentReleasedRowsVanish` | Releasing an unsent dispatch deletes its exact `RateAttemptRow`. | An abandoned `#d<n>` row at `t=30s` stretches a 60s window until `t=90s`. | **PASS** |
| `ReleasedAdmissionImpliesNoSentDispatch` | An admission with any sent or uncertain dispatch never transitions to `"released"`. | Sent or uncertain attempts look refunded and drop their terminal outcome/concurrency hold. | **PASS** |
| `ConcurrencyHoldExact` | Releasing an unsent `#d<n>` restores `prior_dispatch_completed`, freeing the slot after a completed send while preserving an uncertain predecessor's hold. | Unsent retries either leak durable concurrency slots or release an in-flight uncertain hold. | **PASS** |
| `WindowCountsOnlySentDebits` | Once settled or released, every row still counted in the active trailing window belongs to a sent dispatch. | Buckets stay throttled past the expiry of the last real upstream call. | **PASS** |
| `ReservedParentRowSurvivesPurge` | While an admission is still `reserved`, purge never deletes its parent `RateAttemptRow` (POLYWEBMCP-30 P2). | A subsequent `charge_strict_dispatch` retry copies zero parent rows and becomes untracked. | **PASS** (mutant killed in 52 distinct states) |
| `PurgeRespectsActiveWindow` | Purge deletes a row only after settlement and strictly past both its original window and the bucket's current (possibly widened) active window (POLYWEBMCP-30 P1/P2). | Widening a bucket then purging deletes in-window rows so admission denies before purge and admits after. | **PASS** (mutant killed in 59 distinct states) |

## Bounds & Assumptions

- **Bounds:** `MAX_RETRIES = 2` (dispatches `d0`, `#d1`, `#d2`), `WINDOW = 2`, `MAX_TIME = 3`.
- **Assumptions:** SQLite `BEGIN IMMEDIATE` serializes each `LimitRepository` call; `_CapacityCharger.finalize` releases unstarted dispatches before settling started dispatches in the same attempt group.
