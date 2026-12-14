----------------------- MODULE StrictDispatchRelease -----------------------
(*
  Faithful TLA+ model of Polyweb's multi-dispatch strict rate & concurrency
  lifecycle (POLYWEBMCP-101): reserve_strict, complete_dispatch,
  charge_strict_dispatch (#d<n>), release_strict(dispatch_id=...), settle_strict,
  and _CapacityCharger._release_unsent / finalize.

  Covered source files:
    - src/polyweb/persistence/limit_repository.py
        LimitRepository.reserve_strict / reserve_attempt
        LimitRepository.charge_strict_dispatch
        LimitRepository.complete_dispatch
        LimitRepository.release_strict (_release_strict_child / _release_strict_parent)
        LimitRepository.settle_strict
    - src/polyweb/persistence/limit_strict.py
        StrictReservation (dispatch_id, release_dispatch)
        _open_reserved_count
    - src/polyweb/services/monitoring.py
        _CapacityCharger.end / _release_unsent / finalize / _finalize_group / _finalize_started

  Each action in Next maps to one atomic SQLite BEGIN IMMEDIATE transaction or
  one synchronous _CapacityCharger step.
*)

EXTENDS Naturals, Integers

CONSTANTS
    MAX_RETRIES, \* Max #d<n> retry dispatches under one attempt (e.g., 2)
    WINDOW,      \* Sliding rate window length in ticks (e.g., 2)
    MAX_TIME     \* Clock horizon in ticks (e.g., 3)

Dispatches == 0..MAX_RETRIES
ChildDispatches == 1..MAX_RETRIES
SentStates == {"sent_open", "sent_completed", "sent_uncertain", "sent_succeeded"}

VARIABLES
    now,               \* Wall-clock tick 0..MAX_TIME
    \* --- LimitAdmissionRow state & strict JSON payload (limit_repository.py) ---
    admState,          \* "none" | "reserved" | "finalized" | "released"
    admOutcome,        \* "none" | "completed" | "failed" | "uncertain"
    dispatchCompleted, \* payload["dispatch_completed"]
    dispatchCount,     \* monotonic payload["dispatch_count"] in 0..MAX_RETRIES
    activeChild,       \* 0 (none) or n in 1..MAX_RETRIES for active_dispatch_id = A#dn
    priorCompleted,    \* payload["prior_dispatch_completed"] captured at charge_strict_dispatch
    \* --- RateAttemptRow table (limit_rows.py) ---
    rateRowAt,         \* [Dispatches -> (-1)..MAX_TIME], -1 = absent, >=0 = attempted_at
    \* --- _CapacityCharger ghost tracking per dispatch (monitoring.py) ---
    dispState          \* [Dispatches -> {"none","unsent","sent_open","sent_completed","sent_uncertain","sent_succeeded","released"}]

vars == <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
          activeChild, priorCompleted, rateRowAt, dispState>>

TypeOK ==
    /\ now \in 0..MAX_TIME
    /\ admState \in {"none", "reserved", "finalized", "released"}
    /\ admOutcome \in {"none", "completed", "failed", "uncertain"}
    /\ dispatchCompleted \in BOOLEAN
    /\ dispatchCount \in 0..MAX_RETRIES
    /\ activeChild \in 0..MAX_RETRIES
    /\ priorCompleted \in BOOLEAN
    /\ rateRowAt \in [Dispatches -> (-1)..MAX_TIME]
    /\ dispState \in [Dispatches -> {"none", "unsent", "sent_open", "sent_completed",
                                     "sent_uncertain", "sent_succeeded", "released"}]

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

\* Matches _open_reserved_count in src/polyweb/persistence/limit_strict.py
HoldsConcurrencySlot ==
    \/ (admState = "reserved" /\ ~dispatchCompleted)
    \/ (admState = "finalized" /\ admOutcome = "uncertain")

\* Step 1: reserve_strict / reserve_attempt creates parent admission & rate row at `now`.
ReserveInitial ==
    /\ admState = "none"
    /\ admState' = "reserved"
    /\ admOutcome' = "none"
    /\ dispatchCompleted' = FALSE
    /\ dispatchCount' = 0
    /\ activeChild' = 0
    /\ priorCompleted' = FALSE
    /\ rateRowAt' = [rateRowAt EXCEPT ![0] = now]
    /\ dispState' = [dispState EXCEPT ![0] = "unsent"]
    /\ UNCHANGED now

\* Step 2: send starts upstream I/O (_CapacityCharger.mark_started / runner begin).
StartDispatch(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ dispState[d] = "unsent"
    /\ dispState' = [dispState EXCEPT ![d] = "sent_open"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, rateRowAt>>

\* Step 3a: known retryable HTTP response -> complete_dispatch clears active child & frees slot.
CompleteRetryableHttp(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ dispState[d] = "sent_open"
    /\ dispatchCompleted' = TRUE
    /\ activeChild' = 0
    /\ priorCompleted' = FALSE
    /\ dispState' = [dispState EXCEPT ![d] = "sent_completed"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCount, rateRowAt>>

\* Step 3b: transport failure (no HTTP status) -> receipt is uncertain, slot stays held.
TransportUncertain(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ dispState[d] = "sent_open"
    /\ dispState' = [dispState EXCEPT ![d] = "sent_uncertain"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, rateRowAt>>

\* Step 3c: upstream HTTP 200 success.
VendorSucceed(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ dispState[d] = "sent_open"
    /\ dispState' = [dispState EXCEPT ![d] = "sent_succeeded"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, rateRowAt>>

\* Step 4: retry replays reserved attempt -> charge_strict_dispatch writes monotonic #d<n>.
ChargeNextDispatch ==
    /\ admState = "reserved"
    /\ dispatchCount < MAX_RETRIES
    /\ \A d \in Dispatches : dispState[d] \notin {"unsent", "sent_open", "sent_succeeded"}
    /\ \E d \in Dispatches : dispState[d] \in {"sent_completed", "sent_uncertain"}
    /\ LET n == dispatchCount + 1
       IN /\ dispatchCount' = n
          /\ priorCompleted' = dispatchCompleted
          /\ dispatchCompleted' = FALSE
          /\ activeChild' = n
          /\ rateRowAt' = [rateRowAt EXCEPT ![n] = now]
          /\ dispState' = [dispState EXCEPT ![n] = "unsent"]
    /\ UNCHANGED <<now, admState, admOutcome>>

\* Step 5a: initial attempt never started -> release_strict(dispatch_id=None) releases parent.
ReleaseUnsentParent ==
    /\ admState = "reserved"
    /\ dispState[0] = "unsent"
    /\ ~dispatchCompleted
    /\ dispatchCount = 0
    /\ \A k \in ChildDispatches : rateRowAt[k] = -1
    /\ admState' = "released"
    /\ rateRowAt' = [rateRowAt EXCEPT ![0] = -1]
    /\ dispState' = [dispState EXCEPT ![0] = "released"]
    /\ UNCHANGED <<now, admOutcome, dispatchCompleted, dispatchCount, activeChild, priorCompleted>>

\* Step 5b: charged retry #d<n> abandoned before send -> release_strict(dispatch_id=A#d<n>).
ReleaseUnsentChild(d) ==
    /\ d \in ChildDispatches
    /\ admState = "reserved"
    /\ dispState[d] = "unsent"
    /\ activeChild = d
    /\ rateRowAt' = [rateRowAt EXCEPT ![d] = -1]
    /\ dispatchCompleted' = priorCompleted
    /\ activeChild' = 0
    /\ priorCompleted' = FALSE
    /\ dispState' = [dispState EXCEPT ![d] = "released"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCount>>

\* Step 5c: duplicate or stale release_strict on a used parent or inactive child is a safe no-op.
DuplicateOrStaleRelease(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ IF d = 0
       THEN dispatchCompleted \/ dispatchCount > 0 \/ (\E k \in ChildDispatches : rateRowAt[k] # -1)
       ELSE activeChild # d
    /\ UNCHANGED vars

\* Step 6: _CapacityCharger.finalize settles started sends after all unsent dispatches are released.
FinalizeAttempt ==
    /\ admState = "reserved"
    /\ \A d \in Dispatches : dispState[d] \notin {"unsent", "sent_open"}
    /\ \E d \in Dispatches : dispState[d] \in SentStates
    /\ LET outcome ==
           IF \E d \in Dispatches : dispState[d] = "sent_succeeded" THEN "completed"
           ELSE IF \E d \in Dispatches : dispState[d] = "sent_uncertain" THEN "uncertain"
           ELSE "failed"
       IN /\ admState' = "finalized"
          /\ admOutcome' = outcome
          /\ activeChild' = 0
          /\ priorCompleted' = FALSE
    /\ UNCHANGED <<now, dispatchCompleted, dispatchCount, rateRowAt, dispState>>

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
    \/ \E d \in Dispatches : TransportUncertain(d)
    \/ \E d \in Dispatches : VendorSucceed(d)
    \/ ChargeNextDispatch
    \/ ReleaseUnsentParent
    \/ \E d \in ChildDispatches : ReleaseUnsentChild(d)
    \/ \E d \in Dispatches : DuplicateOrStaleRelease(d)
    \/ FinalizeAttempt
    \/ TickClock
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants
\* ---------------------------------------------------------------------------

\* INV-1: Every dispatch that reached the vendor (sent or uncertain) keeps its rate debit.
SentDebitsSurvive ==
    \A d \in Dispatches : dispState[d] \in SentStates => rateRowAt[d] # -1

\* INV-2: Every released unsent dispatch has its rate row removed (never extends the window).
UnsentReleasedRowsVanish ==
    \A d \in Dispatches : dispState[d] = "released" => rateRowAt[d] = -1

\* INV-3: An admission with any sent or uncertain dispatch can never transition to "released".
ReleasedAdmissionImpliesNoSentDispatch ==
    admState = "released" => \A d \in Dispatches : dispState[d] \notin SentStates

\* INV-4: Durable concurrency matches live/uncertain sends and never leaks after unsent release.
ConcurrencyHoldExact ==
    /\ (admState = "released" => ~HoldsConcurrencySlot)
    /\ (admState = "finalized" /\ admOutcome \in {"completed", "failed"} => ~HoldsConcurrencySlot)
    /\ (admState = "finalized" /\ admOutcome = "uncertain" => HoldsConcurrencySlot)
    /\ (admState = "reserved"
        /\ (\A d \in Dispatches : dispState[d] \notin {"unsent", "sent_open", "sent_uncertain", "sent_succeeded"})
        => ~HoldsConcurrencySlot)

\* INV-5: Once settled or released, every rate row still counted in the trailing window belongs to a sent dispatch.
WindowCountsOnlySentDebits ==
    admState \in {"finalized", "released"} =>
        \A d \in Dispatches :
            (rateRowAt[d] # -1 /\ now - rateRowAt[d] < WINDOW) => dispState[d] \in SentStates

=============================================================================
