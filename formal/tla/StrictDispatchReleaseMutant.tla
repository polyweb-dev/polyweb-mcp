-------------------- MODULE StrictDispatchReleaseMutant --------------------
(*
  MUTATION CHECK for POLYWEBMCP-101 (LimitRepository.release_strict).

  Reproduces the pre-fix bug: releasing an unsent #d<n> retry deletes the
  parent rate row (d = 0) and flips the admission row to "released", leaving
  the unsent #d<n> retry row in provider_rate_attempts.

  Expected TLC result: MUST FAIL on `SentDebitsSurvive` (and also violates
  `UnsentReleasedRowsVanish`, `ReleasedAdmissionImpliesNoSentDispatch`, and
  `WindowCountsOnlySentDebits`).
*)

EXTENDS Naturals, Integers

CONSTANTS
    MAX_RETRIES,
    WINDOW,
    MAX_TIME

Dispatches == 0..MAX_RETRIES
ChildDispatches == 1..MAX_RETRIES
SentStates == {"sent_open", "sent_completed", "sent_uncertain", "sent_succeeded"}

VARIABLES
    now,
    admState,
    admOutcome,
    dispatchCompleted,
    dispatchCount,
    activeChild,
    priorCompleted,
    rateRowAt,
    dispState

vars == <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
          activeChild, priorCompleted, rateRowAt, dispState>>

Init ==
    /\ now = 0
    /\ admState = "none"
    /\ admOutcome = "none"
    /\ dispatchCompleted = FALSE
    /\ dispatchCount = 0
    /\ activeChild = 0
    /\ priorCompleted = FALSE
    /\ rateRowAt = [d \in Dispatches |-> -1]
    /\ dispState = [d \in Dispatches |-> "none"]

ReserveInitial ==
    /\ admState = "none"
    /\ admState' = "reserved"
    /\ rateRowAt' = [rateRowAt EXCEPT ![0] = now]
    /\ dispState' = [dispState EXCEPT ![0] = "unsent"]
    /\ UNCHANGED <<now, admOutcome, dispatchCompleted, dispatchCount, activeChild, priorCompleted>>

StartDispatch(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ dispState[d] = "unsent"
    /\ dispState' = [dispState EXCEPT ![d] = "sent_open"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, rateRowAt>>

CompleteRetryableHttp(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ dispState[d] = "sent_open"
    /\ dispatchCompleted' = TRUE
    /\ activeChild' = 0
    /\ dispState' = [dispState EXCEPT ![d] = "sent_completed"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCount, priorCompleted, rateRowAt>>

ChargeNextDispatch ==
    /\ admState = "reserved"
    /\ dispatchCount < MAX_RETRIES
    /\ \A d \in Dispatches : dispState[d] \notin {"unsent", "sent_open", "sent_succeeded"}
    /\ \E d \in Dispatches : dispState[d] = "sent_completed"
    /\ LET n == dispatchCount + 1
       IN /\ dispatchCount' = n
          /\ dispatchCompleted' = FALSE
          /\ activeChild' = n
          /\ rateRowAt' = [rateRowAt EXCEPT ![n] = now]
          /\ dispState' = [dispState EXCEPT ![n] = "unsent"]
    /\ UNCHANGED <<now, admState, admOutcome, priorCompleted>>

\* BROKEN MUTANT ACTION (pre-fix release_strict): deletes parent rate row (d=0),
\* flips admission to "released", and leaves child #d<n> rate row behind.
ReleaseUnsentChildBroken(d) ==
    /\ d \in ChildDispatches
    /\ admState = "reserved"
    /\ dispState[d] = "unsent"
    /\ admState' = "released"
    /\ rateRowAt' = [rateRowAt EXCEPT ![0] = -1]
    /\ dispState' = [dispState EXCEPT ![d] = "released"]
    /\ UNCHANGED <<now, admOutcome, dispatchCompleted, dispatchCount, activeChild, priorCompleted>>

TickClock ==
    /\ now < MAX_TIME
    /\ now' = now + 1
    /\ UNCHANGED <<admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, rateRowAt, dispState>>

Done ==
    /\ admState \in {"finalized", "released"}
    /\ now = MAX_TIME
    /\ UNCHANGED vars

Next ==
    \/ ReserveInitial
    \/ \E d \in Dispatches : StartDispatch(d)
    \/ \E d \in Dispatches : CompleteRetryableHttp(d)
    \/ ChargeNextDispatch
    \/ \E d \in ChildDispatches : ReleaseUnsentChildBroken(d)
    \/ TickClock
    \/ Done

Spec == Init /\ [][Next]_vars

SentDebitsSurvive ==
    \A d \in Dispatches : dispState[d] \in SentStates => rateRowAt[d] # -1

=============================================================================
