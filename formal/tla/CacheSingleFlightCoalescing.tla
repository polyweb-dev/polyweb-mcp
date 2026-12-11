---------------------- MODULE CacheSingleFlightCoalescing ----------------------
(*
  Faithful TLA+ model of Polyweb's SingleFlightCoalescer + CacheService two-stage
  L2 semantic lookup & upstream miss/write coalescing protocol.

  Covered source files:
    - src/polyweb/infrastructure/singleflight.py
        SingleFlightCoalescer.do (ignores done flights, awaits shielded cleanup on
        all-waiter cancel), SingleFlightCoalescer.aclose
    - src/polyweb/services/cache_service.py
        CacheService.execute_search / _lookup_semantic_coalesced / execute_fetch:
          * Never enters L2 or upstream singleflight when ~decision.allow_read
          * Scopes L2 flight_key by project_id + semantic/rerank policy tuple so
            ~allow_semantic and stricter-policy callers never coalesce onto an
            incompatible L2 flight
          * Scopes upstream flight_key by attribution.project_id
          * Runs cacheability check + L1/L3 write-through + miss telemetry INSIDE
            the flight task so leader cancel never drops writes while followers wait
          * Followers never stamp cached=True when upstream response is uncacheable
*)

EXTENDS FiniteSets

CONSTANTS
    Callers,    \* {"c1", "c2"}
    Projects    \* {"p1", "p2"}

VARIABLES
    \* Immutable per-trace request/upstream configuration chosen in Init
    allowRead,                   \* [Callers -> BOOLEAN]
    allowSemantic,               \* [Callers -> BOOLEAN]
    project,                     \* [Callers -> Projects]
    l2Present,                   \* BOOLEAN
    upstreamCacheable,           \* BOOLEAN
    \* Per-project L2 semantic lookup singleflight (only allowRead /\ allowSemantic enter)
    l2State,                     \* [Projects -> {"none", "l2_lookup", "done"}]
    l2Hit,                       \* [Projects -> BOOLEAN]
    l2Waiters,                   \* [Projects -> SUBSET Callers]
    \* Per-project upstream singleflight state (flight_key scoped by project_id)
    flightLeader,                \* [Projects -> Callers \cup {"none"}]
    flightWaiters,               \* [Projects -> SUBSET Callers]
    flightState,                 \* [Projects -> {"none", "upstream", "writing_l1", "done"}]
    flightOutcome,               \* [Projects -> {"none", "upstream_cacheable", "upstream_uncacheable", "upstream_error"}]
    \* Per-caller observed outcome
    callerPhase,                 \* [Callers -> {"idle", "waiting_l2", "after_l2_miss", "waiting_flight", "done_bypass", "done_l2", "done_flight", "cancelled", "errored"}]
    callerRespCached,            \* [Callers -> BOOLEAN]
    callerRespFromL2,            \* [Callers -> BOOLEAN]
    callerErrorFromOtherProject, \* [Callers -> BOOLEAN]
    \* Durable L1 & miss-telemetry state
    l1Written,                   \* [Projects -> BOOLEAN]
    missEventLogged              \* [Projects -> BOOLEAN]

vars == <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
          l2State, l2Hit, l2Waiters,
          flightLeader, flightWaiters, flightState, flightOutcome,
          callerPhase, callerRespCached, callerRespFromL2,
          callerErrorFromOtherProject, l1Written, missEventLogged>>

TypeOK ==
    /\ allowRead \in [Callers -> BOOLEAN]
    /\ allowSemantic \in [Callers -> BOOLEAN]
    /\ project \in [Callers -> Projects]
    /\ l2Present \in BOOLEAN
    /\ upstreamCacheable \in BOOLEAN
    /\ l2State \in [Projects -> {"none", "l2_lookup", "done"}]
    /\ l2Hit \in [Projects -> BOOLEAN]
    /\ l2Waiters \in [Projects -> SUBSET Callers]
    /\ flightLeader \in [Projects -> Callers \cup {"none"}]
    /\ flightWaiters \in [Projects -> SUBSET Callers]
    /\ flightState \in [Projects -> {"none", "upstream", "writing_l1", "done"}]
    /\ flightOutcome \in [Projects -> {"none", "upstream_cacheable", "upstream_uncacheable", "upstream_error"}]
    /\ callerPhase \in [Callers -> {"idle", "waiting_l2", "after_l2_miss", "waiting_flight",
                                    "done_bypass", "done_l2", "done_flight", "cancelled", "errored"}]
    /\ callerRespCached \in [Callers -> BOOLEAN]
    /\ callerRespFromL2 \in [Callers -> BOOLEAN]
    /\ callerErrorFromOtherProject \in [Callers -> BOOLEAN]
    /\ l1Written \in [Projects -> BOOLEAN]
    /\ missEventLogged \in [Projects -> BOOLEAN]

Init ==
    /\ allowRead \in [Callers -> BOOLEAN]
    /\ allowSemantic \in [Callers -> BOOLEAN]
    /\ project \in [Callers -> Projects]
    /\ l2Present \in BOOLEAN
    /\ upstreamCacheable \in BOOLEAN
    /\ l2State = [p \in Projects |-> "none"]
    /\ l2Hit = [p \in Projects |-> FALSE]
    /\ l2Waiters = [p \in Projects |-> {}]
    /\ flightLeader = [p \in Projects |-> "none"]
    /\ flightWaiters = [p \in Projects |-> {}]
    /\ flightState = [p \in Projects |-> "none"]
    /\ flightOutcome = [p \in Projects |-> "none"]
    /\ callerPhase = [c \in Callers |-> "idle"]
    /\ callerRespCached = [c \in Callers |-> FALSE]
    /\ callerRespFromL2 = [c \in Callers |-> FALSE]
    /\ callerErrorFromOtherProject = [c \in Callers |-> FALSE]
    /\ l1Written = [p \in Projects |-> FALSE]
    /\ missEventLogged = [p \in Projects |-> FALSE]

\* Caller with allowRead=FALSE (no_cache / max_age=0 / live=True) skips BOTH
\* L2 and upstream singleflight and runs fresh upstream directly.
DirectBypass(c) ==
    /\ callerPhase[c] = "idle"
    /\ ~allowRead[c]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "done_bypass"]
    /\ callerRespCached' = [callerRespCached EXCEPT ![c] = FALSE]
    /\ callerRespFromL2' = [callerRespFromL2 EXCEPT ![c] = FALSE]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, l2Waiters,
                   flightLeader, flightWaiters, flightState, flightOutcome,
                   callerErrorFromOtherProject, l1Written, missEventLogged>>

\* Stage 1: L2 semantic singleflight (only callers with allowRead /\ allowSemantic).
StartL2Flight(c) ==
    LET p == project[c] IN
    /\ callerPhase[c] = "idle"
    /\ allowRead[c]
    /\ allowSemantic[c]
    /\ l2State[p] \in {"none", "done"}
    /\ l2Waiters[p] = {}
    /\ l2State' = [l2State EXCEPT ![p] = "l2_lookup"]
    /\ l2Hit' = [l2Hit EXCEPT ![p] = FALSE]
    /\ l2Waiters' = [l2Waiters EXCEPT ![p] = {c}]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "waiting_l2"]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   flightLeader, flightWaiters, flightState, flightOutcome,
                   callerRespCached, callerRespFromL2, callerErrorFromOtherProject,
                   l1Written, missEventLogged>>

JoinL2Flight(c) ==
    LET p == project[c] IN
    /\ callerPhase[c] = "idle"
    /\ allowRead[c]
    /\ allowSemantic[c]
    /\ l2State[p] = "l2_lookup"
    /\ l2Waiters' = [l2Waiters EXCEPT ![p] = @ \cup {c}]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "waiting_l2"]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, flightLeader, flightWaiters, flightState, flightOutcome,
                   callerRespCached, callerRespFromL2, callerErrorFromOtherProject,
                   l1Written, missEventLogged>>

L2Complete(p) ==
    /\ l2State[p] = "l2_lookup"
    /\ l2Waiters[p] # {}
    /\ l2State' = [l2State EXCEPT ![p] = "done"]
    /\ l2Hit' = [l2Hit EXCEPT ![p] = l2Present]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2Waiters, flightLeader, flightWaiters, flightState, flightOutcome,
                   callerPhase, callerRespCached, callerRespFromL2,
                   callerErrorFromOtherProject, l1Written, missEventLogged>>

CallerObserveL2Hit(c) ==
    LET p == project[c] IN
    /\ callerPhase[c] = "waiting_l2"
    /\ l2State[p] = "done"
    /\ l2Hit[p]
    /\ l2Waiters' = [l2Waiters EXCEPT ![p] = @ \ {c}]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "done_l2"]
    /\ callerRespCached' = [callerRespCached EXCEPT ![c] = TRUE]
    /\ callerRespFromL2' = [callerRespFromL2 EXCEPT ![c] = TRUE]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, flightLeader, flightWaiters, flightState, flightOutcome,
                   callerErrorFromOtherProject, l1Written, missEventLogged>>

CallerObserveL2Miss(c) ==
    LET p == project[c] IN
    /\ callerPhase[c] = "waiting_l2"
    /\ l2State[p] = "done"
    /\ ~l2Hit[p]
    /\ l2Waiters' = [l2Waiters EXCEPT ![p] = @ \ {c}]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "after_l2_miss"]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, flightLeader, flightWaiters, flightState, flightOutcome,
                   callerRespCached, callerRespFromL2, callerErrorFromOtherProject,
                   l1Written, missEventLogged>>

CallerCancelL2(c) ==
    LET p == project[c]
        remaining == l2Waiters[p] \ {c} IN
    /\ callerPhase[c] = "waiting_l2"
    /\ l2State[p] = "l2_lookup"
    /\ l2Waiters' = [l2Waiters EXCEPT ![p] = remaining]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "cancelled"]
    /\ IF remaining = {}
       THEN /\ l2State' = [l2State EXCEPT ![p] = "none"]
            /\ l2Hit' = [l2Hit EXCEPT ![p] = FALSE]
       ELSE UNCHANGED <<l2State, l2Hit>>
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   flightLeader, flightWaiters, flightState, flightOutcome,
                   callerRespCached, callerRespFromL2, callerErrorFromOtherProject,
                   l1Written, missEventLogged>>

ReadyForUpstreamFlight(c) ==
    \/ (callerPhase[c] = "idle" /\ allowRead[c] /\ ~allowSemantic[c])
    \/ callerPhase[c] = "after_l2_miss"

\* Stage 2: Project-scoped upstream singleflight (never joins a done flight).
StartFlight(c) ==
    LET p == project[c] IN
    /\ ReadyForUpstreamFlight(c)
    /\ flightState[p] \in {"none", "done"}
    /\ flightWaiters[p] = {}
    /\ flightLeader' = [flightLeader EXCEPT ![p] = c]
    /\ flightWaiters' = [flightWaiters EXCEPT ![p] = {c}]
    /\ flightState' = [flightState EXCEPT ![p] = "upstream"]
    /\ flightOutcome' = [flightOutcome EXCEPT ![p] = "none"]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "waiting_flight"]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, l2Waiters,
                   callerRespCached, callerRespFromL2, callerErrorFromOtherProject,
                   l1Written, missEventLogged>>

JoinFlight(c) ==
    LET p == project[c] IN
    /\ ReadyForUpstreamFlight(c)
    /\ flightState[p] \in {"upstream", "writing_l1"}
    /\ flightWaiters' = [flightWaiters EXCEPT ![p] = @ \cup {c}]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "waiting_flight"]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, l2Waiters,
                   flightLeader, flightState, flightOutcome,
                   callerRespCached, callerRespFromL2, callerErrorFromOtherProject,
                   l1Written, missEventLogged>>

UpstreamComplete(p) ==
    /\ flightState[p] = "upstream"
    /\ flightWaiters[p] # {}
    /\ flightState' = [flightState EXCEPT ![p] = "writing_l1"]
    /\ flightOutcome' = [flightOutcome EXCEPT ![p] =
                            IF upstreamCacheable THEN "upstream_cacheable"
                            ELSE "upstream_uncacheable"]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, l2Waiters,
                   flightLeader, flightWaiters, callerPhase, callerRespCached,
                   callerRespFromL2, callerErrorFromOtherProject, l1Written, missEventLogged>>

UpstreamFail(p) ==
    /\ flightState[p] = "upstream"
    /\ flightWaiters[p] # {}
    /\ flightState' = [flightState EXCEPT ![p] = "done"]
    /\ flightOutcome' = [flightOutcome EXCEPT ![p] = "upstream_error"]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, l2Waiters,
                   flightLeader, flightWaiters, callerPhase, callerRespCached,
                   callerRespFromL2, callerErrorFromOtherProject, l1Written, missEventLogged>>

FlightWriteAndFinish(p) ==
    /\ flightState[p] = "writing_l1"
    /\ flightWaiters[p] # {}
    /\ missEventLogged' = [missEventLogged EXCEPT ![p] = TRUE]
    /\ l1Written' = [l1Written EXCEPT ![p] =
                        IF flightOutcome[p] = "upstream_cacheable" THEN TRUE ELSE @]
    /\ flightState' = [flightState EXCEPT ![p] = "done"]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, l2Waiters,
                   flightLeader, flightWaiters, flightOutcome,
                   callerPhase, callerRespCached, callerRespFromL2,
                   callerErrorFromOtherProject>>

CallerObserveSuccess(c) ==
    LET p == project[c] IN
    /\ callerPhase[c] = "waiting_flight"
    /\ flightState[p] = "done"
    /\ flightOutcome[p] \in {"upstream_cacheable", "upstream_uncacheable"}
    /\ flightWaiters' = [flightWaiters EXCEPT ![p] = @ \ {c}]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "done_flight"]
    /\ callerRespCached' = [callerRespCached EXCEPT ![c] =
                                (c # flightLeader[p] /\ flightOutcome[p] = "upstream_cacheable")]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, l2Waiters,
                   flightLeader, flightState, flightOutcome, callerRespFromL2,
                   callerErrorFromOtherProject, l1Written, missEventLogged>>

CallerObserveError(c) ==
    LET p == project[c]
        ldr == flightLeader[p] IN
    /\ callerPhase[c] = "waiting_flight"
    /\ flightState[p] = "done"
    /\ flightOutcome[p] = "upstream_error"
    /\ flightWaiters' = [flightWaiters EXCEPT ![p] = @ \ {c}]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "errored"]
    /\ callerErrorFromOtherProject' = [callerErrorFromOtherProject EXCEPT ![c] =
                                           (ldr # "none" /\ project[ldr] # p)]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, l2Waiters,
                   flightLeader, flightState, flightOutcome,
                   callerRespCached, callerRespFromL2, l1Written, missEventLogged>>

CallerCancel(c) ==
    LET p == project[c]
        remaining == flightWaiters[p] \ {c} IN
    /\ callerPhase[c] = "waiting_flight"
    /\ flightState[p] \in {"upstream", "writing_l1"}
    /\ flightWaiters' = [flightWaiters EXCEPT ![p] = remaining]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "cancelled"]
    /\ IF remaining = {}
       THEN /\ flightState' = [flightState EXCEPT ![p] = "none"]
            /\ flightLeader' = [flightLeader EXCEPT ![p] = "none"]
            /\ flightOutcome' = [flightOutcome EXCEPT ![p] = "none"]
       ELSE UNCHANGED <<flightState, flightLeader, flightOutcome>>
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, upstreamCacheable,
                   l2State, l2Hit, l2Waiters,
                   callerRespCached, callerRespFromL2, callerErrorFromOtherProject,
                   l1Written, missEventLogged>>

Done ==
    /\ \A c \in Callers : callerPhase[c] \in {"done_bypass", "done_l2", "done_flight", "cancelled", "errored"}
    /\ UNCHANGED vars

Next ==
    \/ \E c \in Callers : DirectBypass(c)
    \/ \E c \in Callers : StartL2Flight(c)
    \/ \E c \in Callers : JoinL2Flight(c)
    \/ \E p \in Projects : L2Complete(p)
    \/ \E c \in Callers : CallerObserveL2Hit(c)
    \/ \E c \in Callers : CallerObserveL2Miss(c)
    \/ \E c \in Callers : CallerCancelL2(c)
    \/ \E c \in Callers : StartFlight(c)
    \/ \E c \in Callers : JoinFlight(c)
    \/ \E p \in Projects : UpstreamComplete(p)
    \/ \E p \in Projects : UpstreamFail(p)
    \/ \E p \in Projects : FlightWriteAndFinish(p)
    \/ \E c \in Callers : CallerObserveSuccess(c)
    \/ \E c \in Callers : CallerObserveError(c)
    \/ \E c \in Callers : CallerCancel(c)
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants
\* ---------------------------------------------------------------------------

\* INV-1: A caller with allowRead=FALSE never receives a cached/coalesced response.
NoBypassCoalesce ==
    \A c \in Callers : callerRespCached[c] => allowRead[c]

\* INV-2: Only callers with BOTH allowRead=TRUE and allowSemantic=TRUE ever receive an L2 hit.
NoCrossPolicyCoalesce ==
    \A c \in Callers : callerRespFromL2[c] => (allowRead[c] /\ allowSemantic[c])

\* INV-3: If a cacheable flight serves any caller (even after leader cancel), L1 write
\* and miss telemetry must have completed inside the flight.
NoDroppedWriteThroughOnLeaderCancel ==
    \A p \in Projects :
        (flightOutcome[p] = "upstream_cacheable"
         /\ \E c \in Callers : project[c] = p /\ callerPhase[c] = "done_flight")
        => (l1Written[p] /\ missEventLogged[p])

\* INV-4: An uncacheable upstream response (secret/CAPTCHA) is never stamped cached=TRUE.
NoUncacheableResponseCoalescedAsCached ==
    \A c \in Callers :
        (callerPhase[c] = "done_flight" /\ flightOutcome[project[c]] = "upstream_uncacheable")
        => ~callerRespCached[c]

\* INV-5: One project's upstream error never contaminates another project.
NoCrossProjectErrorContamination ==
    \A c \in Callers : ~callerErrorFromOtherProject[c]

\* INV-6: Once all waiters leave/cancel, no active L2 or upstream flight remains orphaned.
NoOrphanFlightOnAllCancel ==
    \A p \in Projects :
        /\ (flightWaiters[p] = {} => flightState[p] \in {"none", "done"})
        /\ (l2Waiters[p] = {} => l2State[p] \in {"none", "done"})

=============================================================================
