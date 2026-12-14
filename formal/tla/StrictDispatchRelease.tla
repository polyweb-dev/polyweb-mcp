----------------------- MODULE StrictDispatchRelease -----------------------
(*
  Faithful TLA+ model of Polyweb's multi-dispatch strict rate, concurrency,
  and expired rate-attempt purge lifecycle (POLYWEBMCP-101, POLYWEBMCP-30):
  reserve_strict, complete_dispatch, charge_strict_dispatch (#d<n>),
  release_strict(dispatch_id=...), settle_strict, purge_expired_attempts,
  window widening, and _CapacityCharger._release_unsent / finalize.

  Covered source files:
    - src/polyweb/persistence/limit_repository.py
        LimitRepository.reserve_strict / reserve_attempt
        LimitRepository.charge_strict_dispatch
        LimitRepository.complete_dispatch
        LimitRepository.release_strict (_release_strict_child / _release_strict_parent)
        LimitRepository.settle_strict
        LimitRepository.purge_expired_attempts
    - src/polyweb/persistence/limit_purge.py
        purge_expired_rate_attempts (active-window + reserved-admission guards)
    - src/polyweb/persistence/limit_strict.py
        StrictReservation (dispatch_id, release_dispatch)
        _open_reserved_count, _durable_dispatch_templates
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
    \* --- Active bucket window (key_pools / project_pool_allocations, may widen) ---
    activeWindow,      \* WINDOW or WINDOW + 1 after operator widens bucket window (P1)
    \* --- _CapacityCharger ghost tracking per dispatch (monitoring.py) ---
    dispState,         \* [Dispatches -> {"none","unsent","sent_open","sent_completed","sent_uncertain","sent_succeeded","released"}]
    sentAt,            \* [Dispatches -> (-1)..MAX_TIME], ghost creation tick for active-window invariant
    purgedAt,          \* [Dispatches -> (-1)..MAX_TIME], tick when PurgeExpired deleted row (-1 if never)
    purgedWindow       \* [Dispatches -> {0, WINDOW, WINDOW + 1}], activeWindow observed when purged

vars == <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
          activeChild, priorCompleted, rateRowAt, activeWindow, dispState,
          sentAt, purgedAt, purgedWindow>>

TypeOK ==
    /\ now \in 0..MAX_TIME
    /\ admState \in {"none", "reserved", "finalized", "released"}
    /\ admOutcome \in {"none", "completed", "failed", "uncertain"}
    /\ dispatchCompleted \in BOOLEAN
    /\ dispatchCount \in 0..MAX_RETRIES
    /\ activeChild \in 0..MAX_RETRIES
    /\ priorCompleted \in BOOLEAN
    /\ rateRowAt \in [Dispatches -> (-1)..MAX_TIME]
    /\ activeWindow \in {WINDOW, WINDOW + 1}
    /\ dispState \in [Dispatches -> {"none", "unsent", "sent_open", "sent_completed",
                                     "sent_uncertain", "sent_succeeded", "released"}]
    /\ sentAt \in [Dispatches -> (-1)..MAX_TIME]
    /\ purgedAt \in [Dispatches -> (-1)..MAX_TIME]
    /\ purgedWindow \in [Dispatches -> {0, WINDOW, WINDOW + 1}]

Init ==
    /\ now = 0
    /\ admState = "none"
    /\ admOutcome = "none"
    /\ dispatchCompleted = FALSE
    /\ dispatchCount = 0
    /\ activeChild = 0
    /\ priorCompleted = FALSE
    /\ rateRowAt = [d \in Dispatches |-> -1]
    /\ activeWindow = WINDOW
    /\ dispState = [d \in Dispatches |-> "none"]
    /\ sentAt = [d \in Dispatches |-> -1]
    /\ purgedAt = [d \in Dispatches |-> -1]
    /\ purgedWindow = [d \in Dispatches |-> 0]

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
    /\ sentAt' = [sentAt EXCEPT ![0] = now]
    /\ UNCHANGED <<now, activeWindow, purgedAt, purgedWindow>>

\* Step 2: send starts upstream I/O (_CapacityCharger.mark_started / runner begin).
StartDispatch(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ dispState[d] = "unsent"
    /\ dispState' = [dispState EXCEPT ![d] = "sent_open"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, rateRowAt, activeWindow, sentAt,
                   purgedAt, purgedWindow>>

\* Step 3a: known retryable HTTP response -> complete_dispatch clears active child & frees slot.
CompleteRetryableHttp(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ dispState[d] = "sent_open"
    /\ dispatchCompleted' = TRUE
    /\ activeChild' = 0
    /\ priorCompleted' = FALSE
    /\ dispState' = [dispState EXCEPT ![d] = "sent_completed"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCount, rateRowAt, activeWindow,
                   sentAt, purgedAt, purgedWindow>>

\* Step 3b: transport failure (no HTTP status) -> receipt is uncertain, slot stays held.
TransportUncertain(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ dispState[d] = "sent_open"
    /\ dispState' = [dispState EXCEPT ![d] = "sent_uncertain"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, rateRowAt, activeWindow, sentAt,
                   purgedAt, purgedWindow>>

\* Step 3c: upstream HTTP 200 success.
VendorSucceed(d) ==
    /\ d \in Dispatches
    /\ admState = "reserved"
    /\ dispState[d] = "sent_open"
    /\ dispState' = [dispState EXCEPT ![d] = "sent_succeeded"]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, rateRowAt, activeWindow, sentAt,
                   purgedAt, purgedWindow>>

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
          /\ sentAt' = [sentAt EXCEPT ![n] = now]
    /\ UNCHANGED <<now, admState, admOutcome, activeWindow, purgedAt, purgedWindow>>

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
    /\ UNCHANGED <<now, admOutcome, dispatchCompleted, dispatchCount, activeChild,
                   priorCompleted, activeWindow, sentAt, purgedAt, purgedWindow>>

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
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCount, activeWindow, sentAt,
                   purgedAt, purgedWindow>>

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
    /\ UNCHANGED <<now, dispatchCompleted, dispatchCount, rateRowAt, activeWindow,
                   dispState, sentAt, purgedAt, purgedWindow>>

\* Step 7: Operator widens the stable bucket's configured rate window (P1).
WidenWindow ==
    /\ activeWindow = WINDOW
    /\ activeWindow' = WINDOW + 1
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, rateRowAt, dispState, sentAt,
                   purgedAt, purgedWindow>>

\* Step 8: Scheduled purge_expired_attempts(now) deletes only rows past both their
\* original window and the bucket's active window, never touching reserved admissions.
PurgeExpired ==
    /\ admState # "reserved"
    /\ \E d \in Dispatches :
           /\ rateRowAt[d] # -1
           /\ now - rateRowAt[d] >= WINDOW
           /\ now - rateRowAt[d] >= activeWindow
    /\ LET eligible(d) ==
           rateRowAt[d] # -1 /\ now - rateRowAt[d] >= WINDOW /\ now - rateRowAt[d] >= activeWindow
       IN /\ rateRowAt' = [d \in Dispatches |-> IF eligible(d) THEN -1 ELSE rateRowAt[d]]
          /\ purgedAt' = [d \in Dispatches |-> IF eligible(d) THEN now ELSE purgedAt[d]]
          /\ purgedWindow' = [d \in Dispatches |-> IF eligible(d) THEN activeWindow ELSE purgedWindow[d]]
    /\ UNCHANGED <<now, admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, activeWindow, dispState, sentAt>>

TickClock ==
    /\ now < MAX_TIME
    /\ now' = now + 1
    /\ UNCHANGED <<admState, admOutcome, dispatchCompleted, dispatchCount,
                   activeChild, priorCompleted, rateRowAt, activeWindow, dispState,
                   sentAt, purgedAt, purgedWindow>>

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
    \/ WidenWindow
    \/ PurgeExpired
    \/ TickClock
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants
\* ---------------------------------------------------------------------------

\* INV-1: Every dispatch that reached the vendor keeps its rate debit unless
\* legally purged after settlement and expiry past both original and active windows.
SentDebitsSurvive ==
    \A d \in Dispatches :
        (dispState[d] \in SentStates /\ purgedAt[d] = -1) => rateRowAt[d] # -1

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

\* INV-5: Once settled or released, every rate row still counted in the active trailing window belongs to a sent dispatch.
WindowCountsOnlySentDebits ==
    admState \in {"finalized", "released"} =>
        \A d \in Dispatches :
            (rateRowAt[d] # -1 /\ now - rateRowAt[d] < activeWindow) => dispState[d] \in SentStates

\* INV-6 (P2): While an admission is still reserved (can replay/charge retries), its parent rate row survives purge.
ReservedParentRowSurvivesPurge ==
    admState = "reserved" => rateRowAt[0] # -1

\* INV-7 (P1/P2): Any purged row was purged only after settlement and strictly past both
\* its original window and the bucket's active (possibly widened) window at purge time.
PurgeRespectsActiveWindow ==
    \A d \in Dispatches :
        purgedAt[d] # -1 =>
            /\ admState # "reserved"
            /\ purgedAt[d] - sentAt[d] >= WINDOW
            /\ purgedAt[d] - sentAt[d] >= purgedWindow[d]

=============================================================================
