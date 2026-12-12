---------------- MODULE ExecutionBudgetFailoverCacheMutant ----------------
(* MUTATION CHECK: warm cache hit debits pool_budget and native credits;
   MUST FAIL on invariant `CacheHitZeroCapacityCost`. *)
EXTENDS Naturals, FiniteSets
CONSTANTS Requests, POOL_BUDGET_CAP, REQ_COST, NATIVE_CAP
VARIABLES poolSpent, nativeRemaining, inflightSlots, admState,
    reqPhase, reqHoldsSlot, reqBudgetHeld, dispatchOpen, reqLeg, cachePopulated
vars == <<poolSpent, nativeRemaining, inflightSlots, admState, reqPhase,
          reqHoldsSlot, reqBudgetHeld, dispatchOpen, reqLeg, cachePopulated>>

TypeOK ==
    /\ poolSpent \in 0..(POOL_BUDGET_CAP + Cardinality(Requests) * REQ_COST)
    /\ nativeRemaining \in 0..NATIVE_CAP /\ inflightSlots \in 0..Cardinality(Requests)
    /\ admState \in [Requests -> {"none", "reserved", "finalized", "released"}]
    /\ reqPhase \in [Requests -> {"idle", "cache_hit"}]
    /\ reqHoldsSlot \in [Requests -> BOOLEAN] /\ reqBudgetHeld \in [Requests -> BOOLEAN]
    /\ dispatchOpen \in [Requests -> BOOLEAN] /\ reqLeg \in [Requests -> 1..2]
    /\ cachePopulated \in BOOLEAN

Init ==
    /\ poolSpent = 0 /\ nativeRemaining = NATIVE_CAP /\ inflightSlots = 0
    /\ admState = [r \in Requests |-> "none"] /\ reqPhase = [r \in Requests |-> "idle"]
    /\ reqHoldsSlot = [r \in Requests |-> FALSE] /\ reqBudgetHeld = [r \in Requests |-> FALSE]
    /\ dispatchOpen = [r \in Requests |-> FALSE] /\ reqLeg = [r \in Requests |-> 1]
    /\ cachePopulated = TRUE

\* BROKEN MUTANT ACTION: warm cache hit debits pool budget and native credits
CacheHitDebitsBudget(r) ==
    /\ reqPhase[r] = "idle" /\ cachePopulated /\ poolSpent + REQ_COST <= POOL_BUDGET_CAP
    /\ poolSpent' = poolSpent + REQ_COST
    /\ nativeRemaining' = IF nativeRemaining >= REQ_COST THEN nativeRemaining - REQ_COST ELSE 0
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "cache_hit"]
    /\ UNCHANGED <<inflightSlots, admState, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, cachePopulated>>

Done == (\A r \in Requests : reqPhase[r] = "cache_hit") /\ UNCHANGED vars
Next == (\E r \in Requests : CacheHitDebitsBudget(r)) \/ Done
Spec == Init /\ [][Next]_vars

CacheHitZeroCapacityCost ==
    /\ \A r \in Requests : reqPhase[r] = "cache_hit" =>
        admState[r] = "none" /\ ~reqHoldsSlot[r] /\ ~reqBudgetHeld[r] /\ ~dispatchOpen[r] /\ reqLeg[r] = 1
    /\ (\A r \in Requests : reqPhase[r] \in {"idle", "cache_hit"} /\ reqLeg[r] = 1) =>
        poolSpent = 0 /\ nativeRemaining = NATIVE_CAP /\ inflightSlots = 0
=============================================================================
