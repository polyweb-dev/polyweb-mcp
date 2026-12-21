------------------ MODULE CacheSingleFlightCoalescingMutant ------------------
(*
  MUTATION CHECK for CacheSingleFlightCoalescing.

  Reproduces the core singleflight coalescing bugs:
    1. Callers with allowRead=FALSE join an existing singleflight instead of
       bypassing to upstream directly (`NoBypassCoalesce`).
    2. Write-through runs outside the flight task (leader-only), so leader
       cancellation while a follower waits drops L1 write-through
       (`NoDroppedWriteThroughOnLeaderCancel`).

  Expected TLC result: MUST FAIL on `NoBypassCoalesce` or
  `NoDroppedWriteThroughOnLeaderCancel`.
*)

EXTENDS FiniteSets

CONSTANTS
    Callers,
    Projects

VARIABLES
    allowRead,
    project,
    upstreamCacheable,
    flightLeader,
    flightWaiters,
    flightState,
    flightOutcome,
    callerPhase,
    callerRespCached,
    l1Written,
    missEventLogged

vars == <<allowRead, project, upstreamCacheable,
          flightLeader, flightWaiters, flightState, flightOutcome,
          callerPhase, callerRespCached, l1Written, missEventLogged>>

TypeOK ==
    /\ allowRead \in [Callers -> BOOLEAN]
    /\ project \in [Callers -> Projects]
    /\ upstreamCacheable \in BOOLEAN
    /\ flightLeader \in Callers \cup {"none"}
    /\ flightWaiters \subseteq Callers
    /\ flightState \in {"none", "upstream", "done"}
    /\ flightOutcome \in {"none", "upstream_cacheable", "upstream_uncacheable"}
    /\ callerPhase \in [Callers -> {"idle", "waiting_flight", "done", "cancelled"}]
    /\ callerRespCached \in [Callers -> BOOLEAN]
    /\ l1Written \in BOOLEAN
    /\ missEventLogged \in BOOLEAN

Init ==
    /\ allowRead \in [Callers -> BOOLEAN]
    /\ project \in [Callers -> Projects]
    /\ upstreamCacheable \in BOOLEAN
    /\ flightLeader = "none"
    /\ flightWaiters = {}
    /\ flightState = "none"
    /\ flightOutcome = "none"
    /\ callerPhase = [c \in Callers |-> "idle"]
    /\ callerRespCached = [c \in Callers |-> FALSE]
    /\ l1Written = FALSE
    /\ missEventLogged = FALSE

\* BROKEN MUTANT: enters singleflight even when ~allowRead[c] and across projects
StartOrJoinFlight(c) ==
    /\ callerPhase[c] = "idle"
    /\ IF flightState \in {"none", "done"} /\ flightWaiters = {}
       THEN /\ flightLeader' = c
            /\ flightWaiters' = {c}
            /\ flightState' = "upstream"
            /\ flightOutcome' = "none"
       ELSE /\ flightState = "upstream"
            /\ flightLeader' = flightLeader
            /\ flightWaiters' = flightWaiters \cup {c}
            /\ flightState' = flightState
            /\ flightOutcome' = flightOutcome
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "waiting_flight"]
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   callerRespCached, l1Written, missEventLogged>>

\* BROKEN MUTANT: completes flight WITHOUT running write-through inside flight
UpstreamFinishNoWrite ==
    /\ flightState = "upstream"
    /\ flightWaiters # {}
    /\ flightState' = "done"
    /\ flightOutcome' = IF upstreamCacheable THEN "upstream_cacheable" ELSE "upstream_uncacheable"
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   flightLeader, flightWaiters, callerPhase, callerRespCached,
                   l1Written, missEventLogged>>

\* Leader writes L1 only if leader wasn't cancelled; follower stamps cached=TRUE blindly
CallerObserve(c) ==
    /\ callerPhase[c] = "waiting_flight"
    /\ flightState = "done"
    /\ flightWaiters' = flightWaiters \ {c}
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "done"]
    /\ IF c = flightLeader
       THEN /\ callerRespCached' = [callerRespCached EXCEPT ![c] = FALSE]
            /\ l1Written' = (l1Written \/ flightOutcome = "upstream_cacheable")
            /\ missEventLogged' = TRUE
       ELSE /\ callerRespCached' = [callerRespCached EXCEPT ![c] = TRUE]
            /\ UNCHANGED <<l1Written, missEventLogged>>
    /\ UNCHANGED <<allowRead, project, upstreamCacheable, flightLeader, flightState, flightOutcome>>

CallerCancel(c) ==
    /\ callerPhase[c] = "waiting_flight"
    /\ flightState = "upstream"
    /\ flightWaiters' = flightWaiters \ {c}
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "cancelled"]
    /\ IF flightWaiters \ {c} = {}
       THEN /\ flightState' = "none"
            /\ flightLeader' = "none"
            /\ flightOutcome' = "none"
       ELSE UNCHANGED <<flightState, flightLeader, flightOutcome>>
    /\ UNCHANGED <<allowRead, project, upstreamCacheable,
                   callerRespCached, l1Written, missEventLogged>>

Done ==
    /\ \A c \in Callers : callerPhase[c] \in {"done", "cancelled"}
    /\ UNCHANGED vars

Next ==
    \/ \E c \in Callers : StartOrJoinFlight(c)
    \/ UpstreamFinishNoWrite
    \/ \E c \in Callers : CallerObserve(c)
    \/ \E c \in Callers : CallerCancel(c)
    \/ Done

Spec == Init /\ [][Next]_vars

NoBypassCoalesce ==
    \A c \in Callers : callerRespCached[c] => allowRead[c]

NoDroppedWriteThroughOnLeaderCancel ==
    (flightOutcome = "upstream_cacheable" /\ \E c \in Callers : callerPhase[c] = "done")
    => (l1Written /\ missEventLogged)

=============================================================================
