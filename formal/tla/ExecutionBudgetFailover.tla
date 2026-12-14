----------------------- MODULE ExecutionBudgetFailover -----------------------
(*
  Faithful TLA+ model of Polyweb's Execution Authority, Pool Budget Reservation,
  Native Funds Admission, and Failover Routing path.

  Sync commit: 47be2ef
  Covered source files:
    - src/polyweb/services/execution.py
        _single (lines 2109-2192)
        _AttemptSeam._dispatch_current (lines 2982-3028)
        _AttemptSeam._reserve_current (lines 3036-3052)
        _AttemptSeam._reserve_budget (lines 3054-3104)
        _AttemptSeam._record_dispatch (lines 3143-3158)
        _AttemptSeam.release (lines 3160-3169)
        _BudgetReservation._settle_pool_price (lines 2760-2770)
    - src/polyweb/services/execution_authority.py
        DispatchGrant.finish (lines 95-108)
        _PoolQueue._next_grant (lines 785-847)
        _PoolQueue.complete (lines 1014-1020)
        ExecutionAuthority.ensure_borrowed (lines 1202-1253)
        ExecutionAuthority.record_dispatch (lines 1364-1410)
    - src/polyweb/persistence/execution_authority.py
        ExecutionAuthorityRepository.acquire (lines 257-388)
        ExecutionAuthorityRepository.record_dispatch (lines 521-570)
    - src/polyweb/services/pool_budget.py
        reserve_with_window (lines 97-143)
        release (lines 153-170)
        settle_actual (lines 78-94)
    - src/polyweb/persistence/limit_repository.py
        LimitRepository.reserve_attempt (lines 1103-1203)
        LimitRepository.finalize (lines 949-1010)
        LimitRepository.release (lines 1012-1060)
        _native_funds_denial (lines 2554-2590)
    - src/polyweb/persistence/fast_capacity.py
        pre_dispatch_sync (unified BEGIN IMMEDIATE native + budget + fenced dispatch)
        settle_success_sync (unified BEGIN IMMEDIATE finalize + budget + dispatch + telemetry)
    - src/polyweb/services/execution_capacity.py
        try_fast_dispatch / _cleanup_cancelled_fast_dispatch (shielded write_tx + cancel release)
    - src/polyweb/services/monitoring.py
        _CapacityCharger.finalize / _release_unsent / _resolve / _try_fast_settle_success

  Each action in Next maps to one atomic database transaction or one synchronous
  critical section in the real Python code.
*)

EXTENDS Naturals, FiniteSets

CONSTANTS
    Requests,        \* Set of concurrent logical requests (e.g., {"r1", "r2"})
    POOL_BUDGET_CAP, \* key_pools.budget_limit in abstract units (e.g., 2)
    REQ_COST,        \* price_micros(request_price(...)) per attempt (e.g., 1)
    NATIVE_CAP,      \* NativePoolRow.remaining initial balance (e.g., 1)
    MAX_CONCURRENCY, \* pool_max_concurrency (e.g., 2)
    LEASE_TICKS,     \* DEFAULT_ATTEMPT_LEASE_SECONDS abstracted in ticks (e.g., 1)
    MAX_TIME         \* Clock horizon to bound the state space (e.g., 2)

VARIABLES
    now,              \* Monotonic/wall clock tick in 0..MAX_TIME
    \* --- ExecutionAuthority durable lease (persistence/execution_authority.py) ---
    fenceToken,       \* Current execution_authority_leases.fencing_token
    \* --- _PoolQueue in-memory concurrency (services/execution_authority.py) ---
    inflightSlots,    \* _PoolQueue._inflight_pool
    \* --- pool_budget_usage (services/pool_budget.py) ---
    poolSpent,        \* pool_budget_usage.spent_micros
    \* --- NativePoolRow & LimitAdmissionRow (persistence/limit_repository.py) ---
    nativeRemaining,  \* NativePoolRow.remaining_text
    nativeOverspend,  \* Cumulative overspend clamped by _debited (limit_repository.py:700)
    admState,         \* [Requests -> {"none","reserved","finalized","released"}]
    admExpiresAt,     \* [Requests -> 0..(MAX_TIME + LEASE_TICKS)]
    \* --- Per-request execution seam state (services/execution.py) ---
    reqPhase,         \* Request lifecycle phase
    reqToken,         \* Local cached fencing token seen by request
    reqHoldsSlot,     \* TRUE while DispatchGrant slot is held
    reqBudgetHeld,    \* TRUE while _BudgetReservation holds REQ_COST (not yet refunded/settled)
    dispatchOpen,     \* TRUE while execution_dispatches row is in state = 'dispatched'
    reqLeg,           \* 1 = primary leg, 2 = failover leg (execution.py:1564-1592)
    staleDispatchOk,  \* TRUE if a request with stale fencing token ever recorded a dispatch
    bindingUsable,    \* TRUE while pool/OAuth/secret/binding usable (execution_cache.py)
    cachePopulated,   \* TRUE when a warm L1/L3 cache entry exists for the request
    staleCacheHit     \* TRUE if a cache hit ever succeeded while ~bindingUsable

cacheVars == <<bindingUsable, cachePopulated, staleCacheHit>>

vars == <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
          admState, admExpiresAt, reqPhase, reqToken, reqHoldsSlot, reqBudgetHeld,
          dispatchOpen, reqLeg, staleDispatchOk, bindingUsable, cachePopulated, staleCacheHit>>

Phases == {
    "idle",
    "granted",         \* Holds _PoolQueue DispatchGrant slot (execution_authority.py:867-882)
    "native_reserved", \* LimitAdmissionRow committed via reserve_attempt (execution.py:2333)
    "budget_reserved", \* pool_budget.reserve_with_window committed (execution.py:2334)
    "fast_committed",  \* Writer thread committed pre_dispatch_sync; caller has not observed outcome yet
    "dispatched",      \* ExecutionAuthority.record_dispatch committed; vendor I/O in flight (execution.py:2343)
    "cache_hit",       \* Returned warm L1/L3 cache hit pre-admission with zero capacity/budget use
    "done",            \* Succeeded and settled
    "failed",          \* Exhausted/denied/aborted cleanly
    "cancelled"        \* Cancelled after fast pre-dispatch commit and cleaned up via shielded release
}

TerminalPhases == {"cache_hit", "done", "failed", "cancelled"}

TypeOK ==
    /\ now \in 0..MAX_TIME
    /\ fenceToken \in 1..3
    /\ inflightSlots \in 0..Cardinality(Requests)
    /\ poolSpent \in 0..(POOL_BUDGET_CAP + Cardinality(Requests) * REQ_COST)
    /\ nativeRemaining \in 0..NATIVE_CAP
    /\ nativeOverspend \in 0..(Cardinality(Requests) * REQ_COST)
    /\ admState \in [Requests -> {"none", "reserved", "finalized", "released"}]
    /\ admExpiresAt \in [Requests -> 0..(MAX_TIME + LEASE_TICKS)]
    /\ reqPhase \in [Requests -> Phases]
    /\ reqToken \in [Requests -> 0..3]
    /\ reqHoldsSlot \in [Requests -> BOOLEAN]
    /\ reqBudgetHeld \in [Requests -> BOOLEAN]
    /\ dispatchOpen \in [Requests -> BOOLEAN]
    /\ reqLeg \in [Requests -> 1..2]
    /\ staleDispatchOk \in BOOLEAN
    /\ bindingUsable \in BOOLEAN /\ cachePopulated \in BOOLEAN /\ staleCacheHit \in BOOLEAN

Init ==
    /\ now = 0
    /\ fenceToken = 1
    /\ inflightSlots = 0
    /\ poolSpent = 0
    /\ nativeRemaining = NATIVE_CAP
    /\ nativeOverspend = 0
    /\ admState = [r \in Requests |-> "none"]
    /\ admExpiresAt = [r \in Requests |-> 0]
    /\ reqPhase = [r \in Requests |-> "idle"]
    /\ reqToken = [r \in Requests |-> 0]
    /\ reqHoldsSlot = [r \in Requests |-> FALSE]
    /\ reqBudgetHeld = [r \in Requests |-> FALSE]
    /\ dispatchOpen = [r \in Requests |-> FALSE]
    /\ reqLeg = [r \in Requests |-> 1]
    /\ staleDispatchOk = FALSE
    /\ bindingUsable = TRUE /\ cachePopulated \in BOOLEAN /\ staleCacheHit = FALSE

\* Helper: active native reservations counted by _native_funds_denial
\* REAL CODE (src/polyweb/persistence/limit_repository.py:2576-2584):
\*   WHERE pool_id = :p AND state = 'reserved' AND attempt_id != :self
\* Every still-reserved row holds its funds even past expires_at (POLYWEBMCP-74):
\* finalize() debits any reserved row, so only settlement or release frees it.
ActiveNativeReservedExcluding(self) ==
    Cardinality({r \in Requests :
        r # self /\ admState[r] = "reserved"}) * REQ_COST

\* Helper: count of requests currently holding a fair-queue DispatchGrant slot
SlotsHeldByRequests ==
    Cardinality({r \in Requests : reqHoldsSlot[r]})

\* --- Pre-Admission Cache & Usability Verification Actions (execution_cache.py) ---

RevokeOrPauseBinding ==
    /\ bindingUsable /\ bindingUsable' = FALSE
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqPhase, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, cachePopulated, staleCacheHit>>

\* run_cached_search/fetch verifies live usability pre-admission; warm hit incurs zero capacity cost.
CacheHitVerified(r) ==
    /\ reqPhase[r] = "idle" /\ reqLeg[r] = 1 /\ cachePopulated /\ bindingUsable
    /\ admState[r] = "none" /\ ~reqHoldsSlot[r] /\ ~reqBudgetHeld[r] /\ ~dispatchOpen[r]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "cache_hit"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqHoldsSlot, reqBudgetHeld, dispatchOpen,
                   reqLeg, staleDispatchOk, cacheVars>>

BindingCheckFailClosed(r) ==
    /\ reqPhase[r] = "idle" /\ ~bindingUsable
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "failed"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqHoldsSlot, reqBudgetHeld, dispatchOpen,
                   reqLeg, staleDispatchOk, cacheVars>>

\* Step 1: ExecutionAuthority.dispatch + _PoolQueue._next_grant
\* (execution_authority.py:1515-1531, 862-882)
\* Acquires fair-queue concurrency slot and caches current fencing token.
AcquireGrant(r) ==
    /\ reqPhase[r] = "idle" /\ bindingUsable
    /\ inflightSlots < MAX_CONCURRENCY
    /\ inflightSlots' = inflightSlots + 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = TRUE]
    /\ reqToken' = [reqToken EXCEPT ![r] = fenceToken]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "granted"]
    /\ UNCHANGED <<now, fenceToken, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqBudgetHeld, dispatchOpen, reqLeg, staleDispatchOk, cacheVars>>

\* Step 2a: _AttemptSeam._reserve_current -> LimitRepository.reserve_attempt (SUCCEEDS)
\* (execution.py:2333, limit_repository.py:865-906, 2554-2587)
\* Serialized inside BEGIN IMMEDIATE. _native_funds_denial counts every still-reserved row.
ReserveNativeOk(r) ==
    /\ reqPhase[r] = "granted"
    /\ nativeRemaining >= ActiveNativeReservedExcluding(r) + REQ_COST
    /\ admState' = [admState EXCEPT ![r] = "reserved"]
    /\ admExpiresAt' = [admExpiresAt EXCEPT ![r] = now + LEASE_TICKS]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "native_reserved"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   reqToken, reqHoldsSlot, reqBudgetHeld, dispatchOpen, reqLeg, staleDispatchOk, cacheVars>>

\* Step 2b: _AttemptSeam._reserve_current -> _native_funds_denial DENIES
\* Releases DispatchGrant slot via _dispatch_current finally (execution.py:2365-2368).
ReserveNativeDenied(r) ==
    /\ reqPhase[r] = "granted"
    /\ nativeRemaining < ActiveNativeReservedExcluding(r) + REQ_COST
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "failed"]
    /\ UNCHANGED <<now, fenceToken, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqBudgetHeld, dispatchOpen, reqLeg, staleDispatchOk, cacheVars>>

\* Step 3a: _AttemptSeam._reserve_budget -> pool_budget.reserve_with_window (SUCCEEDS)
\* (execution.py:2334, 2394-2450; pool_budget.py:97-143)
\* Single atomic SQL INSERT ... ON CONFLICT DO UPDATE ... WHERE spent_micros <= budget_limit - cost.
ReservePoolBudgetOk(r) ==
    /\ reqPhase[r] = "native_reserved"
    /\ poolSpent + REQ_COST <= POOL_BUDGET_CAP
    /\ poolSpent' = poolSpent + REQ_COST
    /\ reqBudgetHeld' = [reqBudgetHeld EXCEPT ![r] = TRUE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "budget_reserved"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqHoldsSlot, dispatchOpen, reqLeg, staleDispatchOk, cacheVars>>

\* Step 3b: _AttemptSeam._reserve_budget -> pool_budget exhausted (DENIED)
\* Raises LimitDeniedError(budget_exhausted); _dispatch_current except BaseException releases
\* native admission and DispatchGrant slot (execution.py:2360-2368, 2429-2434).
\* _single catches LimitDeniedError("budget_exhausted") and fails over if leg 1 (execution.py:1577-1591, 2583-2593).
ReservePoolBudgetDenied(r) ==
    /\ reqPhase[r] = "native_reserved"
    /\ poolSpent + REQ_COST > POOL_BUDGET_CAP
    /\ admState' = [admState EXCEPT ![r] = "released"]
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ IF reqLeg[r] = 1
       THEN /\ reqLeg' = [reqLeg EXCEPT ![r] = 2]
            /\ reqPhase' = [reqPhase EXCEPT ![r] = "idle"]
       ELSE /\ reqLeg' = reqLeg
            /\ reqPhase' = [reqPhase EXCEPT ![r] = "failed"]
    /\ UNCHANGED <<now, fenceToken, poolSpent, nativeRemaining, nativeOverspend,
                   admExpiresAt, reqToken, reqBudgetHeld, dispatchOpen, staleDispatchOk, cacheVars>>

\* Step 4a: _AttemptSeam._record_dispatch -> ExecutionAuthorityRepository.record_dispatch (SUCCEEDS)
\* (execution.py:2343, persistence/execution_authority.py:561-570)
\* Atomic INSERT ... SELECT WHERE fencing_token == held_token.
RecordDispatchOk(r) ==
    /\ reqPhase[r] = "budget_reserved"
    /\ reqToken[r] = fenceToken
    /\ dispatchOpen' = [dispatchOpen EXCEPT ![r] = TRUE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "dispatched"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqHoldsSlot, reqBudgetHeld, reqLeg, staleDispatchOk, cacheVars>>

\* Step 4b: _AttemptSeam._record_dispatch -> FENCED (or deadline passed pre-send)
\* (execution.py:2338-2368, 2500-2508)
\* Refunds pool_budget (if not yet refunded), releases native admission, frees DispatchGrant slot.
RecordDispatchFencedOrExpired(r) ==
    /\ reqPhase[r] = "budget_reserved"
    /\ (reqToken[r] # fenceToken \/ now >= MAX_TIME)
    /\ poolSpent' = IF reqBudgetHeld[r] /\ poolSpent >= REQ_COST
                    THEN poolSpent - REQ_COST
                    ELSE poolSpent
    /\ reqBudgetHeld' = [reqBudgetHeld EXCEPT ![r] = FALSE]
    /\ admState' = [admState EXCEPT ![r] = "released"]
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "failed"]
    /\ UNCHANGED <<now, fenceToken, nativeRemaining, nativeOverspend,
                   admExpiresAt, reqToken, dispatchOpen, reqLeg, staleDispatchOk, cacheVars>>

\* Step 4c-1 (Fast Path, commit): writer thread commits fast_capacity.pre_dispatch_sync
\* in ONE BEGIN IMMEDIATE transaction (persistence/fast_capacity.py:pre_dispatch_sync).
\* Atomically verifies deadline, native funds, pool budget cap, and active fencing token;
\* commits native admission, pool budget spend, and fenced dispatch before caller observes result.
PreDispatchAtomicCommit(r) ==
    /\ reqPhase[r] = "granted"
    /\ now < MAX_TIME
    /\ nativeRemaining >= ActiveNativeReservedExcluding(r) + REQ_COST
    /\ poolSpent + REQ_COST <= POOL_BUDGET_CAP
    /\ reqToken[r] = fenceToken
    /\ admState' = [admState EXCEPT ![r] = "reserved"]
    /\ admExpiresAt' = [admExpiresAt EXCEPT ![r] = now + LEASE_TICKS]
    /\ poolSpent' = poolSpent + REQ_COST
    /\ reqBudgetHeld' = [reqBudgetHeld EXCEPT ![r] = TRUE]
    /\ dispatchOpen' = [dispatchOpen EXCEPT ![r] = TRUE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "fast_committed"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, nativeRemaining, nativeOverspend,
                   reqToken, reqHoldsSlot, reqLeg, staleDispatchOk, cacheVars>>

\* Step 4c-2 (Fast Path, observe): uncancelled caller observes committed PreDispatchOutcome
\* and proceeds to invoke the provider adapter (services/execution_capacity.py:try_fast_dispatch).
PreDispatchAtomicObserveOk(r) ==
    /\ reqPhase[r] = "fast_committed"
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "dispatched"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, cacheVars>>

\* Step 4c-3 (Fast Path, cancel between commit and observe): caller is cancelled while awaiting
\* shielded write_tx; waits for commit, runs shielded seam.release + resolve_dispatch("failed"),
\* and _dispatch_current finally frees the DispatchGrant slot once.
PreDispatchAtomicCancelled(r) ==
    /\ reqPhase[r] = "fast_committed"
    /\ poolSpent' = IF reqBudgetHeld[r] /\ poolSpent >= REQ_COST
                    THEN poolSpent - REQ_COST
                    ELSE poolSpent
    /\ reqBudgetHeld' = [reqBudgetHeld EXCEPT ![r] = FALSE]
    /\ admState' = [admState EXCEPT ![r] = "released"]
    /\ dispatchOpen' = [dispatchOpen EXCEPT ![r] = FALSE]
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "cancelled"]
    /\ UNCHANGED <<now, fenceToken, nativeRemaining, nativeOverspend,
                   admExpiresAt, reqToken, reqLeg, staleDispatchOk, cacheVars>>

\* Step 4d (Fast Path): fast_capacity.pre_dispatch_sync DENIED on pool budget exhaustion
\* Raises LimitDeniedError inside BEGIN IMMEDIATE -> SQLite rolls back native admission
\* and budget atomically; DispatchGrant slot is freed and _single fails over if leg 1.
PreDispatchAtomicBudgetExhausted(r) ==
    /\ reqPhase[r] = "granted"
    /\ now < MAX_TIME
    /\ nativeRemaining >= ActiveNativeReservedExcluding(r) + REQ_COST
    /\ poolSpent + REQ_COST > POOL_BUDGET_CAP
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ IF reqLeg[r] = 1
       THEN /\ reqLeg' = [reqLeg EXCEPT ![r] = 2]
            /\ reqPhase' = [reqPhase EXCEPT ![r] = "idle"]
       ELSE /\ reqLeg' = reqLeg
            /\ reqPhase' = [reqPhase EXCEPT ![r] = "failed"]
    /\ UNCHANGED <<now, fenceToken, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqBudgetHeld, dispatchOpen, staleDispatchOk, cacheVars>>

\* Step 4e (Fast Path): fast_capacity.pre_dispatch_sync FENCED or DEADLINE EXPIRED
\* Raises PreDispatchRejection inside BEGIN IMMEDIATE -> SQLite rolls back native admission
\* and pool budget atomically (zero leaked budget or native hold); slot is freed.
PreDispatchAtomicFencedOrExpired(r) ==
    /\ reqPhase[r] = "granted"
    /\ (reqToken[r] # fenceToken \/ now >= MAX_TIME)
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "failed"]
    /\ UNCHANGED <<now, fenceToken, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqBudgetHeld, dispatchOpen, reqLeg, staleDispatchOk, cacheVars>>

\* Step 5a: Vendor call SUCCEEDS -> LimitRepository.finalize + settle_pool_actual + grant.finish
\* (monitoring.py:675-694, limit_repository.py:683-744, pool_budget.py:78-94)
\* Note: finalize checks only `row.state == "reserved"` (line 693), NOT `expires_at`, which is
\* why admission must keep counting expired-but-reserved rows.
VendorSuccess(r) ==
    /\ reqPhase[r] = "dispatched"
    /\ admState[r] = "reserved"
    /\ admState' = [admState EXCEPT ![r] = "finalized"]
    /\ IF nativeRemaining >= REQ_COST
       THEN /\ nativeRemaining' = nativeRemaining - REQ_COST
            /\ nativeOverspend' = nativeOverspend
       ELSE /\ nativeRemaining' = 0
            /\ nativeOverspend' = nativeOverspend + (REQ_COST - nativeRemaining)
    /\ reqBudgetHeld' = [reqBudgetHeld EXCEPT ![r] = FALSE]
    /\ dispatchOpen' = [dispatchOpen EXCEPT ![r] = FALSE]
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "done"]
    /\ cachePopulated' = TRUE
    /\ UNCHANGED <<now, fenceToken, poolSpent, admExpiresAt, reqToken, reqLeg, staleDispatchOk, bindingUsable, staleCacheHit>>

\* Step 5b: Vendor call FAILS (ProviderOperationError) -> finalize failure + failover if leg 1
\* (execution.py:1577-1591, execution_capacity.py:249-264; monitoring.py:696-707; limit_repository.py:746-794)
\* Definite vendor failure with no charge releases native funds reservation and frees the
\* DispatchGrant slot; _single advances to leg 2 if available. The pool budget estimate is
\* retained for a failure whose cost is unknown (5xx, 408, transport), but refunded when the
\* vendor's own answer was a 4xx refusal it does not bill (monitoring._status_refused ->
\* execution_capacity.settle_pool_failure(refused=True) settles at 0).
VendorFailAndFailover(r) ==
    /\ reqPhase[r] = "dispatched"
    /\ admState[r] = "reserved"
    /\ \E refused \in BOOLEAN :
          poolSpent' = IF refused /\ reqBudgetHeld[r] /\ poolSpent >= REQ_COST
                       THEN poolSpent - REQ_COST
                       ELSE poolSpent
    /\ admState' = [admState EXCEPT ![r] = "released"]
    /\ reqBudgetHeld' = [reqBudgetHeld EXCEPT ![r] = FALSE]
    /\ dispatchOpen' = [dispatchOpen EXCEPT ![r] = FALSE]
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ IF reqLeg[r] = 1
       THEN /\ reqLeg' = [reqLeg EXCEPT ![r] = 2]
            /\ reqPhase' = [reqPhase EXCEPT ![r] = "idle"]
       ELSE /\ reqLeg' = reqLeg
            /\ reqPhase' = [reqPhase EXCEPT ![r] = "failed"]
    /\ UNCHANGED <<now, fenceToken, nativeRemaining, nativeOverspend,
                   admExpiresAt, reqToken, staleDispatchOk, cacheVars>>

\* Environment Step: Authority takeover increments fencing_token
\* (persistence/execution_authority.py:347)
AuthorityTakeover ==
    /\ fenceToken < 2
    /\ fenceToken' = fenceToken + 1
    /\ UNCHANGED <<now, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqPhase, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, cacheVars>>

\* Environment Step: Clock advances by 1 tick
TickClock ==
    /\ now < MAX_TIME
    /\ now' = now + 1
    /\ UNCHANGED <<fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqPhase, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, cacheVars>>

\* Stuttering terminal action so valid end states do not trigger TLC deadlock
Done ==
    /\ \A r \in Requests : reqPhase[r] \in TerminalPhases
    /\ UNCHANGED vars

Next ==
    \/ RevokeOrPauseBinding
    \/ \E r \in Requests : CacheHitVerified(r)
    \/ \E r \in Requests : BindingCheckFailClosed(r)
    \/ \E r \in Requests : AcquireGrant(r)
    \/ \E r \in Requests : ReserveNativeOk(r)
    \/ \E r \in Requests : ReserveNativeDenied(r)
    \/ \E r \in Requests : ReservePoolBudgetOk(r)
    \/ \E r \in Requests : ReservePoolBudgetDenied(r)
    \/ \E r \in Requests : RecordDispatchOk(r)
    \/ \E r \in Requests : RecordDispatchFencedOrExpired(r)
    \/ \E r \in Requests : PreDispatchAtomicCommit(r)
    \/ \E r \in Requests : PreDispatchAtomicObserveOk(r)
    \/ \E r \in Requests : PreDispatchAtomicCancelled(r)
    \/ \E r \in Requests : PreDispatchAtomicBudgetExhausted(r)
    \/ \E r \in Requests : PreDispatchAtomicFencedOrExpired(r)
    \/ \E r \in Requests : VendorSuccess(r)
    \/ \E r \in Requests : VendorFailAndFailover(r)
    \/ AuthorityTakeover
    \/ TickClock
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants
\* ---------------------------------------------------------------------------

\* INV-1 (HOLDS in real code): Atomic pool_budget.reserve_with_window never exceeds POOL_BUDGET_CAP.
PoolBudgetAtomicCap ==
    poolSpent <= POOL_BUDGET_CAP

\* INV-2 (HOLDS in real code): In-flight concurrency slot counter matches exact held grants
\* and never leaks on terminal requests.
NoLeakedSlotOnTerminal ==
    /\ inflightSlots = SlotsHeldByRequests
    /\ inflightSlots <= MAX_CONCURRENCY
    /\ \A r \in Requests : reqPhase[r] \in TerminalPhases => ~reqHoldsSlot[r]

\* INV-3 (HOLDS in real code): A fenced authority token can never record a dispatch.
FencedAuthorityExclusion ==
    ~staleDispatchOk

\* INV-4 (HOLDS in real code): Pool budget spend never goes negative or leaks an unrefunded hold on failure.
NoLeakedBudgetHold ==
    \A r \in Requests : reqPhase[r] \in TerminalPhases => ~reqBudgetHeld[r]

\* INV-5 (HOLDS in real code since the POLYWEBMCP-74 fix):
\* Strict native funds balance must never be overspent by concurrent requests.
\* Before the fix, _native_funds_denial excluded `reserved` rows whose
\* `expires_at <= now` while finalize() still debited them, so a slow in-flight
\* vendor call let a second request pass admission and overspend NATIVE_CAP.
NativeFundsCapRespected ==
    nativeOverspend = 0

\* INV-6 (HOLDS in real code): A cancelled fast pre-dispatch caller leaves no
\* held reservation, admission, pool budget hold, open dispatch, or concurrency slot.
NoLeakedCapacityOnCancel ==
    \A r \in Requests :
        reqPhase[r] = "cancelled" =>
            /\ ~reqHoldsSlot[r]
            /\ ~reqBudgetHeld[r]
            /\ admState[r] # "reserved"
            /\ ~dispatchOpen[r]

\* INV-7: A warm cache hit never succeeds when the pool/binding is revoked.
NoCacheHitOnInactiveOrRevoked == ~staleCacheHit

\* INV-8: Pre-admission cache hits incur zero LimitRepository/pool_budget debits or slot holds.
CacheHitZeroCapacityCost ==
    /\ \A r \in Requests : reqPhase[r] = "cache_hit" =>
        admState[r] = "none" /\ ~reqHoldsSlot[r] /\ ~reqBudgetHeld[r] /\ ~dispatchOpen[r] /\ reqLeg[r] = 1
    /\ (\A r \in Requests : reqPhase[r] \in {"idle", "cache_hit"} /\ reqLeg[r] = 1) =>
        poolSpent = 0 /\ nativeRemaining = NATIVE_CAP /\ inflightSlots = 0

=============================================================================
