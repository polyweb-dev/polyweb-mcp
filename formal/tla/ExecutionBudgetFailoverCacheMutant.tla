---------------- MODULE ExecutionBudgetFailoverCacheMutant ----------------
(*
  MUTATION CHECK for pre-admission cache usability verification in
  ExecutionBudgetFailover (src/polyweb/services/execution_cache.py).

  Deliberately omits the live usability check (`bindingUsable`) in `_verified_plan`
  so a request with a paused pool, tombstoned secret, disconnected OAuth grant, or
  disabled pinned binding can still take `CacheHitUnverified` and return HTTP 200
  from warm cache instead of failing closed.

  Expected TLC result: MUST FAIL on invariant `NoCacheHitOnInactiveOrRevoked`.
*)

EXTENDS Naturals

CONSTANTS
    Requests

VARIABLES
    bindingUsable,
    cachePopulated,
    reqPhase,
    staleCacheHit

vars == <<bindingUsable, cachePopulated, reqPhase, staleCacheHit>>

TypeOK ==
    /\ bindingUsable \in BOOLEAN
    /\ cachePopulated \in BOOLEAN
    /\ reqPhase \in [Requests -> {"idle", "cache_hit", "failed"}]
    /\ staleCacheHit \in BOOLEAN

Init ==
    /\ bindingUsable = TRUE
    /\ cachePopulated = TRUE
    /\ reqPhase = [r \in Requests |-> "idle"]
    /\ staleCacheHit = FALSE

RevokeOrPauseBinding ==
    /\ bindingUsable
    /\ bindingUsable' = FALSE
    /\ UNCHANGED <<cachePopulated, reqPhase, staleCacheHit>>

\* BROKEN MUTANT ACTION: serves warm cache hit without checking `bindingUsable`
CacheHitUnverified(r) ==
    /\ reqPhase[r] = "idle"
    /\ cachePopulated
    /\ reqPhase' = [reqPhase EXCEPT ![r] = "cache_hit"]
    /\ staleCacheHit' = (staleCacheHit \/ ~bindingUsable)
    /\ UNCHANGED <<bindingUsable, cachePopulated>>

Done ==
    /\ \A r \in Requests : reqPhase[r] \in {"cache_hit", "failed"}
    /\ UNCHANGED vars

Next ==
    \/ RevokeOrPauseBinding
    \/ \E r \in Requests : CacheHitUnverified(r)
    \/ Done

Spec == Init /\ [][Next]_vars

NoCacheHitOnInactiveOrRevoked ==
    ~staleCacheHit

=============================================================================
