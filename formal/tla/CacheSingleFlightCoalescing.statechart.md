# Cache Single-Flight Request Coalescing & Write-Through

- **Spec:** [`formal/tla/CacheSingleFlightCoalescing.tla`](CacheSingleFlightCoalescing.tla) ([`.cfg`](CacheSingleFlightCoalescing.cfg))
- **Mutants:**
  - [`formal/tla/CacheSingleFlightCoalescingMutant.tla`](CacheSingleFlightCoalescingMutant.tla) ([`.cfg`](CacheSingleFlightCoalescingMutant.cfg)) — allows `allowRead = FALSE` bypass callers to join singleflight (`NoBypassCoalesce`)
  - [`formal/tla/CacheSingleFlightL2PolicyMutant.tla`](CacheSingleFlightL2PolicyMutant.tla) ([`.cfg`](CacheSingleFlightL2PolicyMutant.cfg)) — allows `allowSemantic = FALSE` callers to join L2 semantic singleflight (`NoCrossPolicyCoalesce`)
- **Covered Code:**
  - `src/polyweb/infrastructure/singleflight.py`: `SingleFlightCoalescer.do`, `SingleFlightCoalescer.aclose`
  - `src/polyweb/services/cache_service.py`: `CacheService.execute_search`, `_lookup_semantic_coalesced`, `_l2_flight_key`, `_recheck_l1_exact`, `_execute_search_miss`, `execute_fetch`, `_finalize_search_upstream`, `_finalize_fetch_upstream`

## Statechart

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> DoneBypass : DirectBypass (allowRead = FALSE skips both L2 and upstream singleflight)
    Idle --> WaitingL2 : StartL2Flight / JoinL2Flight (allowRead & allowSemantic, policy-scoped key)
    WaitingL2 --> Cancelled : CallerCancelL2 (drains L2 flight if last waiter)
    WaitingL2 --> DoneL2 : CallerObserveL2Hit (per-caller attribution, 0ms infer_ms for followers)
    WaitingL2 --> AfterL2Miss : CallerObserveL2Miss
    Idle --> WaitingFlight : StartFlight / JoinFlight (allowRead & ~allowSemantic)
    AfterL2Miss --> WaitingFlight : StartFlight / JoinFlight (project + read_scopes key; double-checked _recheck_l1_exact inside flight)
    WaitingFlight --> Cancelled : CallerCancel (drains flight if last waiter)
    WaitingFlight --> DoneFlight : CallerObserveSuccess (cached=TRUE only for cacheable follower or _recheck_l1_exact hit)
    WaitingFlight --> Errored : CallerObserveError (same-project flight only)
    DoneBypass --> [*]
    DoneL2 --> [*]
    DoneFlight --> [*]
    Cancelled --> [*]
    Errored --> [*]
```

## Invariants & User Harm

| Invariant | Plain-English Promise | User Harm if Broken |
| :--- | :--- | :--- |
| `NoBypassCoalesce` | Callers with `allowRead=FALSE` (`no_cache`, `max_age=0`, `live=True`) never enter L2 or upstream singleflight and never receive a coalesced cached response. | Freshness bypasses silently return stale/cached data instead of live upstream results. |
| `NoCrossPolicyCoalesce` | Only callers with `allowRead=TRUE` and `allowSemantic=TRUE` (and matching `_l2_flight_key` policy tuple) ever receive a coalesced L2 semantic hit. | Strict exact-only callers or tighter threshold callers silently inherit a looser project's semantic match. |
| `NoDroppedWriteThroughOnLeaderCancel` | When the leader cancels while a follower waits on a cacheable flight, L1 write-through and miss telemetry still complete inside the flight. | Followers report `cached=True` while L1 stays empty and misses go unrecorded. |
| `NoUncacheableResponseCoalescedAsCached` | Upstream responses rejected by the secret/CAPTCHA quality gate are never stamped `cached=True` for followers. | Secret-leaking or soft-blocked responses falsely claim cache hits and USD savings. |
| `NoCrossProjectErrorContamination` | Project-and-read-scope keyed `flight_key` prevents one project's upstream error or quota failure from failing another project under `CacheScope.ACCOUNT`. | A broken key or quota limit in Project A fails healthy Project B. |
| `NoOrphanFlightOnAllCancel` | Cancelling all waiters cancels and drains both L2 and upstream flight tasks before callers exit. | Orphaned upstream or embedder dispatches outlive cancellation and race service shutdown. |

## Bounds & Assumptions

- **Bounds:** `Callers = {"c1", "c2"}`, `Projects = {"p1", "p2"}`, all combinations of `allowRead`, `allowSemantic`, `project`, `l2Present`, and `upstreamCacheable`.
- **Assumptions:** Each action maps to one atomic event-loop turn or `await` boundary in `SingleFlightCoalescer.do` and `CacheService`. Double-checked `_recheck_l1_exact` runs inside `_run_flight` under `asyncio.timeout` and fails open on corrupt payloads or DB timeouts.
