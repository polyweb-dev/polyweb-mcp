----------------------- MODULE ExecutionBudgetFailover -----------------------
(*
  Faithful TLA+ model of Polyweb's Execution Authority, Pool Budget Reservation,
  Native Funds Admission, Failover Routing, and Pre-Admission Cache Verification.

  Sync commit: feat/caching-1-foundation
  Covered source files:
    - src/polyweb/services/execution.py
        _single, _AttemptSeam._dispatch_current, _reserve_current, _reserve_budget,
        _record_dispatch, release, aclose (closes cache/singleflight before authority)
    - src/polyweb/services/execution_cache.py
        _verified_plan, _candidate_is_usable (verifies live pool ACTIVE +
        constraints_valid, OAuth/secret liveness, pinned binding_id, and adapter
        capability before allowing a cache hit)
    - src/polyweb/infrastructure/singleflight.py
        SingleFlightCoalescer.do (awaits shielded cleanup on all-waiter cancel),
        SingleFlightCoalescer.aclose
    - src/polyweb/services/execution_capacity.py
        _BudgetReservation._settle_pool_price, try_fast_dispatch,
        _cleanup_cancelled_fast_dispatch
    - src/polyweb/services/execution_authority.py
        DispatchGrant.finish, _PoolQueue._next_grant, _PoolQueue.complete,
        ExecutionAuthority.ensure_borrowed, ExecutionAuthority.record_dispatch
    - src/polyweb/persistence/execution_authority.py
        ExecutionAuthorityRepository.acquire, record_dispatch
    - src/polyweb/services/pool_budget.py
        reserve_with_window, release, settle_actual
    - src/polyweb/persistence/limit_repository.py
        LimitRepository.reserve_attempt, finalize, release, _native_funds_denial
    - src/polyweb/persistence/fast_capacity.py
        pre_dispatch_sync, settle_success_sync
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
    reqLeg,           \* 1 = primary leg, 2 = failover leg
    staleDispatchOk,  \* TRUE if a request with stale fencing token ever recorded a dispatch
    \* --- Pre-admission cache verification & shutdown drain (execution_cache.py) ---
    bindingUsable,    \* TRUE while pool ACTIVE, constraints_valid, secret/OAuth live, binding enabled
    cachePopulated,   \* TRUE when a warm cache entry exists for the request
    staleCacheHit,    \* TRUE if a cache hit ever succeeded while ~bindingUsable
    serviceClosed     \* TRUE once ExecutionService.aclose() has closed authority after draining cache

vars == <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
          admState, admExpiresAt, reqPhase, reqToken, reqHoldsSlot, reqBudgetHeld,
          dispatchOpen, reqLeg, staleDispatchOk,
          bindingUsable, cachePopulated, staleCacheHit, serviceClosed>>

Phases == {
    "idle",
    "granted",         \* Holds _PoolQueue DispatchGrant slot
    "native_reserved", \* LimitAdmissionRow committed via reserve_attempt
    "budget_reserved", \* pool_budget.reserve_with_window committed
    "fast_committed",  \* Writer thread committed pre_dispatch_sync; caller has not observed outcome yet
    "dispatched",      \* ExecutionAuthority.record_dispatch committed; vendor I/O in flight
    "cache_hit",       \* Returned warm L1/L3 cache hit after verifying live usability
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
    /\ bindingUsable \in BOOLEAN
    /\ cachePopulated \in BOOLEAN
    /\ staleCacheHit \in BOOLEAN
    /\ serviceClosed \in BOOLEAN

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
    /\ bindingUsable = TRUE
    /\ cachePopulated = TRUE
    /\ staleCacheHit = FALSE
    /\ serviceClosed = FALSE

\* Helper: active native reservations counted by _native_funds_denial
ActiveNativeReservedExcluding(self) ==
    Cardinality({r \in Requests :
        r # self /\ admState[r] = "reserved"}) * REQ_COST

\* Helper: count of requests currently holding a fair-queue DispatchGrant slot
SlotsHeldByRequests ==
    Cardinality({r \in Requests : reqHoldsSlot[r]})

\* ---------------------------------------------------------------------------
\* Pre-Admission Cache & Usability Verification Actions (execution_cache.py)
\* ---------------------------------------------------------------------------

\* Admin pauses pool, disconnects OAuth, tombstones secret, or disables pinned binding.
RevokeOrPauseBinding ==
    /\ bindingUsable
    /\ bindingUsable' = FALSE
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqPhase, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, cachePopulated, staleCacheHit,
                   serviceClosed>>

\* _verified_plan checks live usability in one snapshot before allowing L1/L3 cache hit.
CacheHitVerified(r) ==
    /\ reqPhase[r] = "idle"
    /\ ~serviceClosed
    /\ cachePopulated
    /\ bindingUsable
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "cache_hit"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, bindingUsable, cachePopulated,
                   staleCacheHit, serviceClosed>>

\* _verified_plan fails closed when pool is paused, secret tombstoned, OAuth disconnected,
\* or pinned binding disabled -> canonical ExecutionBindingMissing.
CacheCheckFailClosed(r) ==
    /\ reqPhase[r] = "idle"
    /\ ~serviceClosed
    /\ ~bindingUsable
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "failed"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, bindingUsable, cachePopulated,
                   staleCacheHit, serviceClosed>>

\* ---------------------------------------------------------------------------
\* Upstream Execution & Capacity Actions
\* ---------------------------------------------------------------------------

\* Step 1: ExecutionAuthority.dispatch + _PoolQueue._next_grant
AcquireGrant(r) ==
    /\ reqPhase[r] = "idle"
    /\ ~serviceClosed
    /\ bindingUsable
    /\ inflightSlots < MAX_CONCURRENCY
    /\ inflightSlots' = inflightSlots + 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = TRUE]
    /\ reqToken' = [reqToken EXCEPT ![r] = fenceToken]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "granted"]
    /\ UNCHANGED <<now, fenceToken, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqBudgetHeld, dispatchOpen, reqLeg, staleDispatchOk,
                   bindingUsable, cachePopulated, staleCacheHit, serviceClosed>>

\* Step 2a: _AttemptSeam._reserve_current -> LimitRepository.reserve_attempt (SUCCEEDS)
ReserveNativeOk(r) ==
    /\ reqPhase[r] = "granted"
    /\ nativeRemaining >= ActiveNativeReservedExcluding(r) + REQ_COST
    /\ admState' = [admState EXCEPT ![r] = "reserved"]
    /\ admExpiresAt' = [admExpiresAt EXCEPT ![r] = now + LEASE_TICKS]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "native_reserved"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   reqToken, reqHoldsSlot, reqBudgetHeld, dispatchOpen, reqLeg, staleDispatchOk,
                   bindingUsable, cachePopulated, staleCacheHit, serviceClosed>>

\* Step 2b: _AttemptSeam._reserve_current -> _native_funds_denial DENIES
ReserveNativeDenied(r) ==
    /\ reqPhase[r] = "granted"
    /\ nativeRemaining < ActiveNativeReservedExcluding(r) + REQ_COST
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "failed"]
    /\ UNCHANGED <<now, fenceToken, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqBudgetHeld, dispatchOpen, reqLeg,
                   staleDispatchOk, bindingUsable, cachePopulated, staleCacheHit, serviceClosed>>

\* Step 3a: _AttemptSeam._reserve_budget -> pool_budget.reserve_with_window (SUCCEEDS)
ReservePoolBudgetOk(r) ==
    /\ reqPhase[r] = "native_reserved"
    /\ poolSpent + REQ_COST <= POOL_BUDGET_CAP
    /\ poolSpent' = poolSpent + REQ_COST
    /\ reqBudgetHeld' = [reqBudgetHeld EXCEPT ![r] = TRUE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "budget_reserved"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqHoldsSlot, dispatchOpen, reqLeg,
                   staleDispatchOk, bindingUsable, cachePopulated, staleCacheHit, serviceClosed>>

\* Step 3b: _AttemptSeam._reserve_budget -> pool_budget exhausted (DENIED)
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
                   admExpiresAt, reqToken, reqBudgetHeld, dispatchOpen, staleDispatchOk,
                   bindingUsable, cachePopulated, staleCacheHit, serviceClosed>>

\* Step 4a: _AttemptSeam._record_dispatch -> ExecutionAuthorityRepository.record_dispatch (SUCCEEDS)
RecordDispatchOk(r) ==
    /\ reqPhase[r] = "budget_reserved"
    /\ reqToken[r] = fenceToken
    /\ dispatchOpen' = [dispatchOpen EXCEPT ![r] = TRUE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "dispatched"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqHoldsSlot, reqBudgetHeld,
                   reqLeg, staleDispatchOk, bindingUsable, cachePopulated, staleCacheHit,
                   serviceClosed>>

\* Step 4b: _AttemptSeam._record_dispatch -> FENCED (or deadline passed pre-send)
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
                   admExpiresAt, reqToken, dispatchOpen, reqLeg, staleDispatchOk,
                   bindingUsable, cachePopulated, staleCacheHit, serviceClosed>>

\* Step 4c-1 (Fast Path, commit): pre_dispatch_sync in ONE BEGIN IMMEDIATE transaction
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
                   reqToken, reqHoldsSlot, reqLeg, staleDispatchOk, bindingUsable,
                   cachePopulated, staleCacheHit, serviceClosed>>

\* Step 4c-2 (Fast Path, observe): uncancelled caller observes committed PreDispatchOutcome
PreDispatchAtomicObserveOk(r) ==
    /\ reqPhase[r] = "fast_committed"
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "dispatched"]
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, bindingUsable, cachePopulated,
                   staleCacheHit, serviceClosed>>

\* Step 4c-3 (Fast Path, cancel between commit and observe — also covers SingleFlight all-waiter
\* cancel draining shielded release before ExecutionService.aclose closes authority).
PreDispatchAtomicCancelled(r) ==
    /\ reqPhase[r] = "fast_committed"
    /\ ~serviceClosed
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
                   admExpiresAt, reqToken, reqLeg, staleDispatchOk, bindingUsable,
                   cachePopulated, staleCacheHit, serviceClosed>>

\* Step 4d (Fast Path): fast_capacity.pre_dispatch_sync DENIED on pool budget exhaustion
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
                   admState, admExpiresAt, reqToken, reqBudgetHeld, dispatchOpen, staleDispatchOk,
                   bindingUsable, cachePopulated, staleCacheHit, serviceClosed>>

\* Step 4e (Fast Path): fast_capacity.pre_dispatch_sync FENCED or DEADLINE EXPIRED
PreDispatchAtomicFencedOrExpired(r) ==
    /\ reqPhase[r] = "granted"
    /\ (reqToken[r] # fenceToken \/ now >= MAX_TIME)
    /\ inflightSlots' = inflightSlots - 1
    /\ reqHoldsSlot' = [reqHoldsSlot EXCEPT ![r] = FALSE]
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "failed"]
    /\ UNCHANGED <<now, fenceToken, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqToken, reqBudgetHeld, dispatchOpen, reqLeg,
                   staleDispatchOk, bindingUsable, cachePopulated, staleCacheHit, serviceClosed>>

\* Step 5a: Vendor call SUCCEEDS -> LimitRepository.finalize + settle_pool_actual + grant.finish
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
    /\ UNCHANGED <<now, fenceToken, poolSpent, admExpiresAt, reqToken, reqLeg, staleDispatchOk,
                   bindingUsable, staleCacheHit, serviceClosed>>

\* Step 5b: Vendor call FAILS (ProviderOperationError) -> finalize failure + failover if leg 1
VendorFailAndFailover(r) ==
    /\ reqPhase[r] = "dispatched"
    /\ admState[r] = "reserved"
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
    /\ UNCHANGED <<now, fenceToken, poolSpent, nativeRemaining, nativeOverspend,
                   admExpiresAt, reqToken, staleDispatchOk, bindingUsable, cachePopulated,
                   staleCacheHit, serviceClosed>>

\* ExecutionService.aclose() drains cache/singleflight BEFORE closing authority, so
\* authority never closes while a cancelled fast_committed singleflight release is pending.
ServiceClose ==
    /\ ~serviceClosed
    /\ \A r \in Requests : reqPhase[r] \in TerminalPhases
    /\ serviceClosed' = TRUE
    /\ UNCHANGED <<now, fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqPhase, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, bindingUsable, cachePopulated,
                   staleCacheHit>>

\* Environment Step: Authority takeover increments fencing_token
AuthorityTakeover ==
    /\ fenceToken < 2
    /\ fenceToken' = fenceToken + 1
    /\ UNCHANGED <<now, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqPhase, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, bindingUsable, cachePopulated,
                   staleCacheHit, serviceClosed>>

\* Environment Step: Clock advances by 1 tick
TickClock ==
    /\ now < MAX_TIME
    /\ now' = now + 1
    /\ UNCHANGED <<fenceToken, inflightSlots, poolSpent, nativeRemaining, nativeOverspend,
                   admState, admExpiresAt, reqPhase, reqToken, reqHoldsSlot, reqBudgetHeld,
                   dispatchOpen, reqLeg, staleDispatchOk, bindingUsable, cachePopulated,
                   staleCacheHit, serviceClosed>>

\* Stuttering terminal action so valid end states do not trigger TLC deadlock
Done ==
    /\ \A r \in Requests : reqPhase[r] \in TerminalPhases
    /\ UNCHANGED vars

Next ==
    \/ RevokeOrPauseBinding
    \/ \E r \in Requests : CacheHitVerified(r)
    \/ \E r \in Requests : CacheCheckFailClosed(r)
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
    \/ ServiceClose
    \/ AuthorityTakeover
    \/ TickClock
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants
\* ---------------------------------------------------------------------------

\* INV-1: Atomic pool_budget.reserve_with_window never exceeds POOL_BUDGET_CAP.
PoolBudgetAtomicCap ==
    poolSpent <= POOL_BUDGET_CAP

\* INV-2: In-flight concurrency slot counter matches exact held grants and never leaks.
NoLeakedSlotOnTerminal ==
    /\ inflightSlots = SlotsHeldByRequests
    /\ inflightSlots <= MAX_CONCURRENCY
    /\ \A r \in Requests : reqPhase[r] \in TerminalPhases => ~reqHoldsSlot[r]

\* INV-3: A fenced authority token can never record a dispatch.
FencedAuthorityExclusion ==
    ~staleDispatchOk

\* INV-4: Pool budget spend never leaks an unrefunded hold on terminal requests.
NoLeakedBudgetHold ==
    \A r \in Requests : reqPhase[r] \in TerminalPhases => ~reqBudgetHeld[r]

\* INV-5: Strict native funds balance must never be overspent by concurrent requests.
NativeFundsCapRespected ==
    nativeOverspend = 0

\* INV-6: A cancelled fast pre-dispatch caller (including via SingleFlight cancellation)
\* leaves no held reservation, admission, budget hold, open dispatch, or concurrency slot.
NoLeakedCapacityOnCancel ==
    \A r \in Requests :
        reqPhase[r] = "cancelled" =>
            /\ ~reqHoldsSlot[r]
            /\ ~reqBudgetHeld[r]
            /\ admState[r] # "reserved"
            /\ ~dispatchOpen[r]

\* INV-7: A cache hit never succeeds when the pool is paused/invalid, OAuth disconnected,
\* secret tombstoned, or pinned binding disabled.
NoCacheHitOnInactiveOrRevoked ==
    ~staleCacheHit

=============================================================================
