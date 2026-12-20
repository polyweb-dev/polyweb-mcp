------------------ MODULE StrictDispatchReleaseWindowMutant ------------------
(*
  MUTATION CHECK for POLYWEBMCP-30 (PR #115 P1 active-window purge defect):
  Respects admState # "reserved" (P2), but deletes finalized rate rows using
  only the original window (now - rateRowAt[d] >= WINDOW), ignoring a widened
  activeWindow (P1).

  Expected TLC result: MUST FAIL on `PurgeRespectsActiveWindow`.
*)

EXTENDS Naturals, Integers

CONSTANTS MAX_RETRIES, WINDOW, MAX_TIME

Dispatches == 0..MAX_RETRIES

VARIABLES now, admState, activeWindow, rateRowAt, sentAt, purgedAt, purgedWindow

vars == <<now, admState, activeWindow, rateRowAt, sentAt, purgedAt, purgedWindow>>

Init ==
    /\ now = 0 /\ admState = "none" /\ activeWindow = WINDOW
    /\ rateRowAt = [d \in Dispatches |-> -1]
    /\ sentAt = [d \in Dispatches |-> -1]
    /\ purgedAt = [d \in Dispatches |-> -1]
    /\ purgedWindow = [d \in Dispatches |-> 0]

ReserveInitial ==
    /\ admState = "none" /\ admState' = "reserved"
    /\ rateRowAt' = [rateRowAt EXCEPT ![0] = now]
    /\ sentAt' = [sentAt EXCEPT ![0] = now]
    /\ UNCHANGED <<now, activeWindow, purgedAt, purgedWindow>>

FinalizeAttempt ==
    /\ admState = "reserved" /\ admState' = "finalized"
    /\ UNCHANGED <<now, activeWindow, rateRowAt, sentAt, purgedAt, purgedWindow>>

WidenWindow ==
    /\ activeWindow = WINDOW /\ activeWindow' = WINDOW + 1
    /\ UNCHANGED <<now, admState, rateRowAt, sentAt, purgedAt, purgedWindow>>

\* BROKEN MUTANT ACTION: respects reserved state (P2) but ignores activeWindow (P1).
PurgeExpiredIgnoresActiveWindow ==
    /\ admState # "reserved"
    /\ \E d \in Dispatches : rateRowAt[d] # -1 /\ now - rateRowAt[d] >= WINDOW
    /\ LET eligible(d) == rateRowAt[d] # -1 /\ now - rateRowAt[d] >= WINDOW
       IN /\ rateRowAt' = [d \in Dispatches |-> IF eligible(d) THEN -1 ELSE rateRowAt[d]]
          /\ purgedAt' = [d \in Dispatches |-> IF eligible(d) THEN now ELSE purgedAt[d]]
          /\ purgedWindow' = [d \in Dispatches |-> IF eligible(d) THEN activeWindow ELSE purgedWindow[d]]
    /\ UNCHANGED <<now, admState, activeWindow, sentAt>>

TickClock ==
    /\ now < MAX_TIME /\ now' = now + 1
    /\ UNCHANGED <<admState, activeWindow, rateRowAt, sentAt, purgedAt, purgedWindow>>

Done == /\ now = MAX_TIME /\ UNCHANGED vars

Next ==
    \/ ReserveInitial \/ FinalizeAttempt \/ WidenWindow
    \/ PurgeExpiredIgnoresActiveWindow \/ TickClock \/ Done

Spec == Init /\ [][Next]_vars

ReservedParentRowSurvivesPurge == admState = "reserved" => rateRowAt[0] # -1

PurgeRespectsActiveWindow ==
    \A d \in Dispatches :
        purgedAt[d] # -1 =>
            /\ admState # "reserved"
            /\ purgedAt[d] - sentAt[d] >= WINDOW
            /\ purgedAt[d] - sentAt[d] >= purgedWindow[d]
=============================================================================
