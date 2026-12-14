------------------ MODULE StrictDispatchReleasePurgeMutant ------------------
(*
  MUTATION CHECK for POLYWEBMCP-30 (PR #115 P1/P2 purge defects):
  Deletes expired provider_rate_attempts rows solely by original window age
  (now - rateRowAt[d] >= WINDOW), ignoring both widened activeWindow (P1)
  and still-reserved admissions (P2).

  Expected TLC result: MUST FAIL on `SentDebitsSurvive` and
  `ReservedParentRowSurvivesPurge`.
*)

EXTENDS Naturals, Integers

CONSTANTS MAX_RETRIES, WINDOW, MAX_TIME

Dispatches == 0..MAX_RETRIES
SentStates == {"sent_open", "sent_completed", "sent_uncertain", "sent_succeeded"}

VARIABLES now, admState, activeWindow, rateRowAt, dispState, sentAt

vars == <<now, admState, activeWindow, rateRowAt, dispState, sentAt>>

Init ==
    /\ now = 0 /\ admState = "none" /\ activeWindow = WINDOW
    /\ rateRowAt = [d \in Dispatches |-> -1]
    /\ dispState = [d \in Dispatches |-> "none"]
    /\ sentAt = [d \in Dispatches |-> -1]

ReserveInitial ==
    /\ admState = "none" /\ admState' = "reserved"
    /\ rateRowAt' = [rateRowAt EXCEPT ![0] = now]
    /\ dispState' = [dispState EXCEPT ![0] = "unsent"]
    /\ sentAt' = [sentAt EXCEPT ![0] = now]
    /\ UNCHANGED <<now, activeWindow>>

StartDispatch ==
    /\ admState = "reserved" /\ dispState[0] = "unsent"
    /\ dispState' = [dispState EXCEPT ![0] = "sent_open"]
    /\ UNCHANGED <<now, admState, activeWindow, rateRowAt, sentAt>>

WidenWindow ==
    /\ activeWindow = WINDOW /\ activeWindow' = WINDOW + 1
    /\ UNCHANGED <<now, admState, rateRowAt, dispState, sentAt>>

\* BROKEN MUTANT ACTION: ignores reserved state (P2) and activeWindow (P1).
PurgeExpiredBroken ==
    /\ \E d \in Dispatches : rateRowAt[d] # -1 /\ now - rateRowAt[d] >= WINDOW
    /\ rateRowAt' = [d \in Dispatches |->
           IF rateRowAt[d] # -1 /\ now - rateRowAt[d] >= WINDOW THEN -1 ELSE rateRowAt[d]]
    /\ UNCHANGED <<now, admState, activeWindow, dispState, sentAt>>

TickClock ==
    /\ now < MAX_TIME /\ now' = now + 1
    /\ UNCHANGED <<admState, activeWindow, rateRowAt, dispState, sentAt>>

Done == /\ now = MAX_TIME /\ UNCHANGED vars

Next == ReserveInitial \/ StartDispatch \/ WidenWindow \/ PurgeExpiredBroken \/ TickClock \/ Done
Spec == Init /\ [][Next]_vars

SentDebitsSurvive ==
    \A d \in Dispatches :
        (dispState[d] \in SentStates
         /\ (admState = "reserved" \/ now - sentAt[d] < activeWindow))
        => rateRowAt[d] # -1

ReservedParentRowSurvivesPurge == admState = "reserved" => rateRowAt[0] # -1
=============================================================================
