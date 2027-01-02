# Cache Single-Flight Request Coalescing & Write-Through

- **Spec:** [`formal/tla/cache/CacheSingleFlightCoalescing.tla`](CacheSingleFlightCoalescing.tla) ([`.cfg`](CacheSingleFlightCoalescing.cfg))
- **Mutant:** [`formal/tla/cache/CacheSingleFlightCoalescingMutant.tla`](CacheSingleFlightCoalescingMutant.tla) ([`.cfg`](CacheSingleFlightCoalescingMutant.cfg))
- **Covered Code:**
  - `src/polyweb/infrastructure/singleflight.py`: `SingleFlightCoalescer.do` (leader/follower coalescing, cancellation, and cleanup; `SingleFlightCoalescer.aclose` shutdown draining is verified by unit tests)
  - Downstream `CacheService` singleflight protocol contract (PR 11): bypass skipping, project-scoped `flight_key` including the Fetch caller freshness budget and effective TTL, in-flight write-through, and uncacheable follower handling

## Statechart

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> DoneBypass : DirectBypass (allowRead = FALSE skips singleflight)
    Idle --> WaitingFlight : StartFlight / JoinFlight (same project, not done)
    WaitingFlight --> Cancelled : CallerCancel (drains flight if last waiter)
    WaitingFlight --> DoneFlight : CallerObserveSuccess (cached=TRUE only for cacheable follower)
    WaitingFlight --> Errored : CallerObserveError (same-project flight only)
    DoneBypass --> [*]
    DoneFlight --> [*]
    Cancelled --> [*]
    Errored --> [*]
```

## Invariants & User Harm

| Invariant | Plain-English Promise | User Harm if Broken |
| :--- | :--- | :--- |
| `NoBypassCoalesce` | Callers with `allowRead=FALSE` (`no_cache`, `max_age=0`, `live=True`) never receive a coalesced cached response. | Freshness bypasses silently return stale/cached data instead of live upstream results. |
| `NoDroppedWriteThroughOnLeaderCancel` | When the leader cancels while a follower waits on a cacheable flight, L1 write-through and miss telemetry still complete inside the flight. | Followers report `cached=True` while L1 stays empty and misses go unrecorded. |
| `NoUncacheableResponseCoalescedAsCached` | Upstream responses rejected by the secret/CAPTCHA quality gate or upstream-origin timestamp validation are never stamped `cached=True` for followers. | Secret-leaking or soft-blocked responses falsely claim cache hits and USD savings. |
| `NoCrossProjectErrorContamination` | Project-scoped `flight_key` prevents one project's upstream error or quota failure from failing another project under `CacheScope.ACCOUNT`. | A broken key or quota limit in Project A fails healthy Project B. |
| `NoOrphanFlightOnAllCancel` | Cancelling all waiters cancels and drains the flight task before callers exit. | Orphaned upstream dispatches outlive cancellation and race service shutdown. |

## Bounds & Assumptions

- **Bounds:** `Callers = {"c1", "c2"}`, `Projects = {"p1", "p2"}`, all combinations of `allowRead`, `project`, and `upstreamCacheable`.
- **Assumptions:** Each action maps to one atomic event-loop turn or `await` boundary in `SingleFlightCoalescer.do` and its downstream `CacheService` caller.

The model abstracts each compatible flight partition as one project. Fetch partitions also include caller freshness and effective TTL, so callers with different freshness budgets cannot join the same flight. A vendor-reported upstream hit is cacheable for followers only after local write-through succeeds. Leader provenance does not authorize follower cache-hit stamping. Policy and provider identity are resolved before constructing the flight context. These refinements preserve the existing invariants without adding an upstream-hit exception.
