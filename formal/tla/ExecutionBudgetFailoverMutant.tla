-------------------- MODULE ExecutionBudgetFailoverMutant --------------------
(*
  MUTATION CHECK for ExecutionBudgetFailover.

  Deliberately breaks pool_budget.reserve_with_window (src/polyweb/services/pool_budget.py:121-135)
  by splitting the atomic SQL `INSERT ... ON CONFLICT DO UPDATE WHERE spent <= limit - cost`
  into a non-atomic two-step check-then-act TOCTOU race:
    1. CheckPoolBudgetTOCTOU: reads `poolSpent + REQ_COST <= POOL_BUDGET_CAP`
    2. CommitPoolBudgetTOCTOU: blindly increments `poolSpent' = poolSpent + REQ_COST`

  Expected TLC result: MUST FAIL on invariant `PoolBudgetAtomicCap` (proving TLC catches
  non-atomic check-then-act overspend races when the SQLite atomic guard is removed).
*)

EXTENDS Naturals, FiniteSets

CONSTANTS
    Requests,
    POOL_BUDGET_CAP,
    REQ_COST,
    MAX_CONCURRENCY

VARIABLES
    inflightSlots,
    poolSpent,
    reqPhase,
    reqHoldsSlot

vars == <<inflightSlots, poolSpent, reqPhase, reqHoldsSlot>>

TypeOK ==
    /\ inflightSlots \in 0..Cardinality(Requests)
    /\ poolSpent \in 0..(POOL_BUDGET_CAP + Cardinality(Requests) * REQ_COST)
    /\ reqPhase \in [Requests -> {"idle", "checked_budget", "reserved_budget", "done", "denied"}]
    /\ reqHoldsSlot \in [Requests -> BOOLEAN]

Init ==
    /\ inflightSlots = 0
    /\ poolSpent = 0
    /\ reqPhase = [r \in Requests |-> "idle"]
    /\ reqHoldsSlot = [r \in Requests |-> FALSE]

\* BROKEN MUTANT STEP 1: Read-only check without holding a write lock
CheckPoolBudgetTOCTOU(r) ==
    /\ reqPhase[r] = "idle"
    /\ inflightSlots < MAX_CONCURRENCY
    /\ poolSpent + REQ_COST <= POOL_BUDGET_CAP
    /\ inflightSlots' = inflightSlots + 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = TRUE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "checked_budget"]
    /\ UNCHANGED <<poolSpent>>

\* Denial path when budget is already full at read time
CheckPoolBudgetDenied(r) ==
    /\ reqPhase[r] = "idle"
    /\ poolSpent + REQ_COST > POOL_BUDGET_CAP
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "denied"]
    /\ UNCHANGED <<inflightSlots, poolSpent, reqHoldsSlot>>

\* BROKEN MUTANT STEP 2: Unconditional post-hoc increment (missing WHERE spent <= cap - cost)
CommitPoolBudgetTOCTOU(r) ==
    /\ reqPhase[r] = "checked_budget"
    /\ poolSpent' = poolSpent + REQ_COST
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "reserved_budget"]
    /\ UNCHANGED <<inflightSlots, reqHoldsSlot>>

CompleteRequest(r) ==
    /\ reqPhase[r] = "reserved_budget"
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "done"]
    /\ UNCHANGED <<poolSpent>>

Done ==
    /\ \A r \in Requests : reqPhase[r] \in {"done", "denied"}
    /\ UNCHANGED vars

Next ==
    \/ \E r \in Requests : CheckPoolBudgetTOCTOU(r)
    \/ \E r \in Requests : CheckPoolBudgetDenied(r)
    \/ \E r \in Requests : CommitPoolBudgetTOCTOU(r)
    \/ \E r \in Requests : CompleteRequest(r)
    \/ Done

Spec == Init /\ [][Next]_vars

\* Target invariant that MUST FAIL on this mutant
PoolBudgetAtomicCap ==
    poolSpent <= POOL_BUDGET_CAP

=============================================================================
