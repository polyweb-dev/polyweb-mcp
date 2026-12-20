---------------- MODULE ExecutionBudgetFailoverCancelMutant ----------------
(*
  MUTATION CHECK for fast pre-dispatch cancellation cleanup in
  ExecutionBudgetFailover (src/polyweb/services/execution_capacity.py).

  Deliberately removes the shielded post-commit release step from
  PreDispatchAtomicCancelled: when a caller is cancelled after the SQLite writer
  thread has already committed `pre_dispatch_sync`, `_dispatch_current` frees
  the fair-queue grant slot, but the committed native/strict admission, pool
  budget hold, and open authority dispatch row are never released.

  Expected TLC result: MUST FAIL on invariant `NoLeakedCapacityOnCancel`
  (proving TLC catches fast pre-dispatch cancellation leaks when shielded
  cleanup is omitted).
*)

EXTENDS Naturals, FiniteSets

CONSTANTS
    Requests,
    POOL_BUDGET_CAP,
    REQ_COST,
    NATIVE_CAP,
    MAX_CONCURRENCY

VARIABLES
    inflightSlots,
    poolSpent,
    nativeRemaining,
    admState,
    reqPhase,
    reqHoldsSlot,
    reqBudgetHeld,
    dispatchOpen

vars == <<inflightSlots, poolSpent, nativeRemaining, admState,
          reqPhase, reqHoldsSlot, reqBudgetHeld, dispatchOpen>>

TypeOK ==
    /\ inflightSlots \in 0..Cardinality(Requests)
    /\ poolSpent \in 0..(POOL_BUDGET_CAP + Cardinality(Requests) * REQ_COST)
    /\ nativeRemaining \in 0..NATIVE_CAP
    /\ admState \in [Requests -> {"none", "reserved", "finalized", "released"}]
    /\ reqPhase \in [Requests -> {"idle", "granted", "fast_committed", "dispatched", "done", "cancelled"}]
    /\ reqHoldsSlot \in [Requests -> BOOLEAN]
    /\ reqBudgetHeld \in [Requests -> BOOLEAN]
    /\ dispatchOpen \in [Requests -> BOOLEAN]

Init ==
    /\ inflightSlots = 0
    /\ poolSpent = 0
    /\ nativeRemaining = NATIVE_CAP
    /\ admState = [r \in Requests |-> "none"]
    /\ reqPhase = [r \in Requests |-> "idle"]
    /\ reqHoldsSlot = [r \in Requests |-> FALSE]
    /\ reqBudgetHeld = [r \in Requests |-> FALSE]
    /\ dispatchOpen = [r \in Requests |-> FALSE]

ActiveNativeReservedExcluding(self) ==
    Cardinality({r \in Requests : r # self /\ admState[r] = "reserved"}) * REQ_COST

AcquireGrant(r) ==
    /\ reqPhase[r] = "idle"
    /\ inflightSlots < MAX_CONCURRENCY
    /\ inflightSlots' = inflightSlots + 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = TRUE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "granted"]
    /\ UNCHANGED <<poolSpent, nativeRemaining, admState, reqBudgetHeld, dispatchOpen>>

PreDispatchAtomicCommit(r) ==
    /\ reqPhase[r] = "granted"
    /\ nativeRemaining >= ActiveNativeReservedExcluding(r) + REQ_COST
    /\ poolSpent + REQ_COST <= POOL_BUDGET_CAP
    /\ admState' = [admState EXCEPT ![r] = "reserved"]
    /\ poolSpent' = poolSpent + REQ_COST
    /\ reqBudgetHeld' = [reqBudgetHeld EXCEPT ![r] = TRUE]
    /\ dispatchOpen' = [dispatchOpen EXCEPT ![r] = TRUE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "fast_committed"]
    /\ UNCHANGED <<inflightSlots, nativeRemaining, reqHoldsSlot>>

PreDispatchAtomicObserveOk(r) ==
    /\ reqPhase[r] = "fast_committed"
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "dispatched"]
    /\ UNCHANGED <<inflightSlots, poolSpent, nativeRemaining, admState, reqHoldsSlot, reqBudgetHeld, dispatchOpen>>

\* BROKEN MUTANT ACTION: caller cancels without awaiting/releasing the committed write_tx
PreDispatchAtomicCancelledNoRelease(r) ==
    /\ reqPhase[r] = "fast_committed"
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "cancelled"]
    /\ UNCHANGED <<poolSpent, nativeRemaining, admState, reqBudgetHeld, dispatchOpen>>

VendorSuccess(r) ==
    /\ reqPhase[r] = "dispatched"
    /\ admState[r] = "reserved"
    /\ admState' = [admState EXCEPT ![r] = "finalized"]
    /\ nativeRemaining' = IF nativeRemaining >= REQ_COST THEN nativeRemaining - REQ_COST ELSE 0
    /\ reqBudgetHeld' = [reqBudgetHeld EXCEPT ![r] = FALSE]
    /\ dispatchOpen' = [dispatchOpen EXCEPT ![r] = FALSE]
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "done"]
    /\ UNCHANGED <<poolSpent>>

Done ==
    /\ \A r \in Requests : reqPhase[r] \in {"done", "cancelled"}
    /\ UNCHANGED vars

Next ==
    \/ \E r \in Requests : AcquireGrant(r)
    \/ \E r \in Requests : PreDispatchAtomicCommit(r)
    \/ \E r \in Requests : PreDispatchAtomicObserveOk(r)
    \/ \E r \in Requests : PreDispatchAtomicCancelledNoRelease(r)
    \/ \E r \in Requests : VendorSuccess(r)
    \/ Done

Spec == Init /\ [][Next]_vars

\* Target invariant that MUST FAIL on this mutant
NoLeakedCapacityOnCancel ==
    \A r \in Requests :
        reqPhase[r] = "cancelled" =>
            /\ ~reqHoldsSlot[r]
            /\ ~reqBudgetHeld[r]
            /\ admState[r] # "reserved"
            /\ ~dispatchOpen[r]

=============================================================================
