---------------------- MODULE CacheSingleFlightCoalescing ----------------------
(*
  Faithful TLA+ model of Polyweb's SingleFlightCoalescer + CacheService miss/write
  coalescing protocol.

  Covered source files:
    - src/polyweb/infrastructure/singleflight.py
        SingleFlightCoalescer.do (leader/follower coalescing, ignores done flights,
        awaits shielded cleanup on all-waiter cancel; shutdown draining in
        SingleFlightCoalescer.aclose is verified by unit tests rather than TLC)
    - Downstream CacheService contract (PR 11, src/polyweb/services/cache_service.py):
        CacheService.execute_search / execute_fetch:
          * Never enters singleflight when ~decision.allow_read
          * Scopes flight_key by attribution.project_id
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
    project,                     \* [Callers -> Projects]
    upstreamCacheable,           \* BOOLEAN
    \* Per-project singleflight state (flight_key scoped by project_id)
    flightLeader,                \* [Projects -> Callers \cup {"none"}]
    flightWaiters,               \* [Projects -> SUBSET Callers]
    flightState,                 \* [Projects -> {"none", "upstream", "writing_l1", "done"}]
    flightOutcome,               \* [Projects -> {"none", "upstream_cacheable", "upstream_uncacheable", "upstream_error"}]
    \* Per-caller observed outcome
    callerPhase,                 \* [Callers -> {"idle", "waiting_flight", "done_bypass", "done_flight", "cancelled", "errored"}]
    callerRespCached,            \* [Callers -> BOOLEAN]
    callerErrorFromOtherProject, \* [Callers -> BOOLEAN]
    \* Durable L1 & miss-telemetry state
    l1Written,                   \* [Projects -> BOOLEAN]
    missEventLogged              \* [Projects -> BOOLEAN]

vars == <<allowRead, project, upstreamCacheable,
          flightLeader, flightWaiters, flightState, flightOutcome,
          callerPhase, callerRespCached, callerErrorFromOtherProject,
          l1Written, missEventLogged>>

TypeOK ==
    /\ allowRead \in [Callers -> BOOLEAN]
    /\ project \in [Callers -> Projects]
    /\ upstreamCacheable \in BOOLEAN
    /\ flightLeader \in [Projects -> Callers \cup {"none"}]
    /\ flightWaiters \in [Projects -> SUBSET Callers]
    /\ flightState \in [Projects -> {"none", "upstream", "writing_l1", "done"}]
    /\ flightOutcome \in [Projects -> {"none", "upstream_cacheable", "upstream_uncacheable", "upstream_error"}]
    /\ callerPhase \in [Callers -> {"idle", "waiting_flight", "done_bypass", "done_flight", "cancelled", "errored"}]
    /\ callerRespCached \in [Callers -> BOOLEAN]
    /\ callerErrorFromOtherProject \in [Callers -> BOOLEAN]
    /\ l1Written \in [Projects -> BOOLEAN]
    /\ missEventLogged \in [Projects -> BOOLEAN]

Init ==
    /\ allowRead \in [Callers -> BOOLEAN]
    /\ project \in [Callers -> Projects]
    /\ upstreamCacheable \in BOOLEAN
    /\ flightLeader = [p \in Projects |-> "none"]
    /\ flightWaiters = [p \in Projects |-> {}]
    /\ flightState = [p \in Projects |-> "none"]
    /\ flightOutcome = [p \in Projects |-> "none"]
    /\ callerPhase = [c \in Callers |-> "idle"]
    /\ callerRespCached = [c \in Callers |-> FALSE]
    /\ callerErrorFromOtherProject = [c \in Callers |-> FALSE]
    /\ l1Written = [p \in Projects |-> FALSE]
    /\ missEventLogged = [p \in Projects |-> FALSE]

\* Caller with allowRead=FALSE (no_cache / max_age=0 / live=True) skips singleflight
\* entirely and runs fresh upstream directly.
DirectBypass(c) ==
    /\ callerPhase[c] = "idle"
    /\ ~allowRead[c]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "done_bypass"]
    /\ callerRespCached' = [callerRespCached EXCEPT ![c] = FALSE]
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   flightLeader, flightWaiters, flightState, flightOutcome,
                   callerErrorFromOtherProject, l1Written, missEventLogged>>

\* Leader starts a new project-scoped flight (never joins a done flight).
StartFlight(c) ==
    LET p == project[c] IN
    /\ callerPhase[c] = "idle"
    /\ allowRead[c]
    /\ flightState[p] \in {"none", "done"}
    /\ flightWaiters[p] = {}
    /\ flightLeader' = [flightLeader EXCEPT ![p] = c]
    /\ flightWaiters' = [flightWaiters EXCEPT ![p] = {c}]
    /\ flightState' = [flightState EXCEPT ![p] = "upstream"]
    /\ flightOutcome' = [flightOutcome EXCEPT ![p] = "none"]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "waiting_flight"]
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   callerRespCached, callerErrorFromOtherProject, l1Written, missEventLogged>>

\* Follower in the SAME project joins an in-progress (not done) flight.
JoinFlight(c) ==
    LET p == project[c] IN
    /\ callerPhase[c] = "idle"
    /\ allowRead[c]
    /\ flightState[p] \in {"upstream", "writing_l1"}
    /\ flightWaiters' = [flightWaiters EXCEPT ![p] = @ \cup {c}]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "waiting_flight"]
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   flightLeader, flightState, flightOutcome,
                   callerRespCached, callerErrorFromOtherProject, l1Written, missEventLogged>>

\* Upstream completes inside the flight task and evaluates cacheability gate.
UpstreamComplete(p) ==
    /\ flightState[p] = "upstream"
    /\ flightWaiters[p] # {}
    /\ flightState' = [flightState EXCEPT ![p] = "writing_l1"]
    /\ flightOutcome' = [flightOutcome EXCEPT ![p] =
                            IF upstreamCacheable THEN "upstream_cacheable"
                            ELSE "upstream_uncacheable"]
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   flightLeader, flightWaiters, callerPhase, callerRespCached,
                   callerErrorFromOtherProject, l1Written, missEventLogged>>

\* Upstream fails inside the flight task.
UpstreamFail(p) ==
    /\ flightState[p] = "upstream"
    /\ flightWaiters[p] # {}
    /\ flightState' = [flightState EXCEPT ![p] = "done"]
    /\ flightOutcome' = [flightOutcome EXCEPT ![p] = "upstream_error"]
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   flightLeader, flightWaiters, callerPhase, callerRespCached,
                   callerErrorFromOtherProject, l1Written, missEventLogged>>

\* Write-through + miss telemetry run INSIDE the flight task before waiters wake.
FlightWriteAndFinish(p) ==
    /\ flightState[p] = "writing_l1"
    /\ flightWaiters[p] # {}
    /\ missEventLogged' = [missEventLogged EXCEPT ![p] = TRUE]
    /\ l1Written' = [l1Written EXCEPT ![p] =
                        IF flightOutcome[p] = "upstream_cacheable" THEN TRUE ELSE @]
    /\ flightState' = [flightState EXCEPT ![p] = "done"]
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   flightLeader, flightWaiters, flightOutcome,
                   callerPhase, callerRespCached, callerErrorFromOtherProject>>

\* Waiting caller observes successful flight completion.
\* Only followers receiving a cacheable response stamp cached=TRUE.
\* Vendor cache hits rejected by local quality/origin gates are upstream_uncacheable.
\* Projects abstract compatible partitions, including Fetch freshness and TTL.
CallerObserveSuccess(c) ==
    LET p == project[c] IN
    /\ callerPhase[c] = "waiting_flight"
    /\ flightState[p] = "done"
    /\ flightOutcome[p] \in {"upstream_cacheable", "upstream_uncacheable"}
    /\ flightWaiters' = [flightWaiters EXCEPT ![p] = @ \ {c}]
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "done_flight"]
    /\ callerRespCached' = [callerRespCached EXCEPT ![c] =
                                (c # flightLeader[p] /\ flightOutcome[p] = "upstream_cacheable")]
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   flightLeader, flightState, flightOutcome,
                   callerErrorFromOtherProject, l1Written, missEventLogged>>

\* Waiting caller observes upstream failure from its own project's flight.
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
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   flightLeader, flightState, flightOutcome,
                   callerRespCached, l1Written, missEventLogged>>

\* Caller cancels while waiting. If other waiters remain, the flight keeps running
\* to finish write-through + miss telemetry. If the last waiter cancels, the flight
\* is cancelled and drained before returning (no orphan flight).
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
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   callerRespCached, callerErrorFromOtherProject, l1Written, missEventLogged>>

Done ==
    /\ \A c \in Callers : callerPhase[c] \in {"done_bypass", "done_flight", "cancelled", "errored"}
    /\ UNCHANGED vars

Next ==
    \/ \E c \in Callers : DirectBypass(c)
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

\* INV-2: If a cacheable flight serves any caller (even after leader cancel), L1 write
\* and miss telemetry must have completed inside the flight.
NoDroppedWriteThroughOnLeaderCancel ==
    \A p \in Projects :
        (flightOutcome[p] = "upstream_cacheable"
         /\ \E c \in Callers : project[c] = p /\ callerPhase[c] = "done_flight")
        => (l1Written[p] /\ missEventLogged[p])

\* INV-3: An uncacheable upstream response (secret/CAPTCHA) is never stamped cached=TRUE.
NoUncacheableResponseCoalescedAsCached ==
    \A c \in Callers :
        (callerPhase[c] = "done_flight" /\ flightOutcome[project[c]] = "upstream_uncacheable")
        => ~callerRespCached[c]

\* INV-4: One project's upstream error never contaminates another project.
NoCrossProjectErrorContamination ==
    \A c \in Callers : ~callerErrorFromOtherProject[c]

\* INV-5: Once all waiters leave/cancel, no active flight remains orphaned.
NoOrphanFlightOnAllCancel ==
    \A p \in Projects : flightWaiters[p] = {} => flightState[p] \in {"none", "done"}

=============================================================================
