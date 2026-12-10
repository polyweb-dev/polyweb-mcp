------------------ MODULE CacheSingleFlightL2PolicyMutant ------------------
(*
  Paired mutant of CacheSingleFlightCoalescing modeling the pre-fix PR #128 bug:
  omitting allowRead / allowSemantic / project_id from the L2 flight_key allows
  a no_cache or semantic-disabled caller to coalesce onto another caller's L2
  semantic flight and receive an L2 semantic hit.

  Expected TLC result: VIOLATES NoCrossPolicyCoalesce (and NoBypassCoalesce).
*)

EXTENDS FiniteSets

CONSTANTS
    Callers,
    Projects

VARIABLES
    allowRead,
    allowSemantic,
    project,
    l2Present,
    l2State,
    l2Hit,
    l2Waiters,
    callerPhase,
    callerRespFromL2

vars == <<allowRead, allowSemantic, project, l2Present,
          l2State, l2Hit, l2Waiters, callerPhase, callerRespFromL2>>

TypeOK ==
    /\ allowRead \in [Callers -> BOOLEAN]
    /\ allowSemantic \in [Callers -> BOOLEAN]
    /\ project \in [Callers -> Projects]
    /\ l2Present \in BOOLEAN
    /\ l2State \in {"none", "l2_lookup", "done"}
    /\ l2Hit \in BOOLEAN
    /\ l2Waiters \subseteq Callers
    /\ callerPhase \in [Callers -> {"idle", "waiting_l2", "done"}]
    /\ callerRespFromL2 \in [Callers -> BOOLEAN]

Init ==
    /\ allowRead \in [Callers -> BOOLEAN]
    /\ allowSemantic \in [Callers -> BOOLEAN]
    /\ project \in [Callers -> Projects]
    /\ l2Present \in BOOLEAN
    /\ l2State = "none"
    /\ l2Hit = FALSE
    /\ l2Waiters = {}
    /\ callerPhase = [c \in Callers |-> "idle"]
    /\ callerRespFromL2 = [c \in Callers |-> FALSE]

\* MUTATION: shared flight_key ignores project_id, allowRead, and allowSemantic!
StartOrJoinUnscopedL2(c) ==
    /\ callerPhase[c] = "idle"
    /\ IF l2State \in {"none", "done"} /\ l2Waiters = {}
       THEN /\ l2State' = "l2_lookup"
            /\ l2Hit' = FALSE
            /\ l2Waiters' = {c}
       ELSE /\ l2State = "l2_lookup"
            /\ l2State' = l2State
            /\ l2Hit' = l2Hit
            /\ l2Waiters' = l2Waiters \cup {c}
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "waiting_l2"]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, callerRespFromL2>>

L2Complete ==
    /\ l2State = "l2_lookup"
    /\ l2Waiters # {}
    /\ l2State' = "done"
    /\ l2Hit' = l2Present
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present,
                   l2Waiters, callerPhase, callerRespFromL2>>

CallerObserve(c) ==
    /\ callerPhase[c] = "waiting_l2"
    /\ l2State = "done"
    /\ l2Waiters' = l2Waiters \ {c}
    /\ callerPhase' = [callerPhase EXCEPT ![c] = "done"]
    /\ callerRespFromL2' = [callerRespFromL2 EXCEPT ![c] = l2Hit]
    /\ UNCHANGED <<allowRead, allowSemantic, project, l2Present, l2State, l2Hit>>

Done ==
    /\ \A c \in Callers : callerPhase[c] = "done"
    /\ UNCHANGED vars

Next ==
    \/ \E c \in Callers : StartOrJoinUnscopedL2(c)
    \/ L2Complete
    \/ \E c \in Callers : CallerObserve(c)
    \/ Done

Spec == Init /\ [][Next]_vars

NoCrossPolicyCoalesce ==
    \A c \in Callers : callerRespFromL2[c] => (allowRead[c] /\ allowSemantic[c])

=============================================================================
