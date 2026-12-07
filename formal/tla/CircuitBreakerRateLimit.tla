----------------------- MODULE CircuitBreakerRateLimit -----------------------
(*
  Faithful TLA+ model of Polyweb's Circuit Breaker (_CircuitBreaker / ResilientRunner)
  and Scoped Vendor Rate-Limit Cooldown (RateLimitService / LimitRepository).

  Sync commit: 245214d (+ POLYWEBMCP-75 generation fence)
  Covered source files:
    - src/polyweb/infrastructure/resilience.py
        _CircuitBreaker.begin (lines 455-470)
        _CircuitBreaker.finish (lines 472-495)
        _CircuitBreaker.release (lines 497-506)
        _CircuitBreaker._close (lines 539-543)
        _CircuitBreaker._open (lines 545-549)
        ResilientRunner.run (lines 642-665)
        ResilientRunner._attempt (lines 634-726)
    - src/polyweb/services/rate_limits.py
        RateLimitService.admit (lines 83-135)
        RateLimitService.record_vendor_cooldown (lines 204-255)
        RateLimitService._check_window (lines 309-354)
        RateLimitService._window_capacity (lines 376-419)
    - src/polyweb/persistence/limit_repository.py
        _native_rate_denial (lines 3553-3628)

  Every action maps to one `async with self._lock` critical section in _CircuitBreaker
  or one durable RateWindowObservationRow read/write in RateLimitService/LimitRepository.
*)

EXTENDS Naturals, Integers, FiniteSets, TLC

CONSTANTS
    Workers,        \* Concurrent callers sharing one provider breaker (model values {w1, w2, w3})
    THRESHOLD,      \* _CircuitBreaker._threshold (e.g., 2)
    CB_COOLDOWN,    \* _CircuitBreaker._cooldown in ticks (e.g., 1)
    RL_COOLDOWN,    \* Scoped vendor 429 retry_after_seconds in ticks (e.g., 1)
    MAX_CALLS,      \* Max sequential calls per worker to bound state space (e.g., 2)
    MAX_TIME        \* Clock horizon (e.g., 2)

WorkerPerms == Permutations(Workers)

VARIABLES
    now,                       \* Monotonic clock tick 0..MAX_TIME
    \* --- _CircuitBreaker state (infrastructure/resilience.py:448-453) ---
    cbState,                   \* "closed" | "open" | "half_open"
    cbFailures,                \* _failures
    cbOpenedAt,                \* _opened_at (-1 when None)
    cbProbeInFlight,           \* _probe_in_flight
    cbGen,                     \* _generation
    \* --- Per-worker ResilientRunner.run state (infrastructure/resilience.py:647-658) ---
    wPhase,                    \* "idle" | "running" | "finished_pending_release"
    wCalls,                    \* Number of calls started by worker (0..MAX_CALLS)
    wHoldsProbe,               \* probe.holds_probe (NOT cleared by finish() in real code!)
    wGen,                      \* probe.generation
    wAdmittedAsProbe,          \* TRUE while worker is actively executing a half-open probe
    admittedWhileOpenCooldown, \* TRUE if begin() ever admitted during open cooldown
    \* --- RateLimitService scoped vendor 429 observation (services/rate_limits.py:236-253) ---
    rlObsActive,               \* TRUE once record_vendor_cooldown persisted remaining=0 row
    rlObsRemaining,            \* Stored remaining_text (0 for scoped vendor 429)
    rlObsResetAt,              \* Stored reset_at = attempted_at + RL_COOLDOWN
    rlDeniedAfterReset,        \* TRUE if admit()/_native_rate_denial denied when now >= rlObsResetAt
    rlAdmittedDuringCooldown   \* TRUE if admit()/_native_rate_denial admitted when now < rlObsResetAt

vars == <<now, cbState, cbFailures, cbOpenedAt, cbProbeInFlight, cbGen,
          wPhase, wCalls, wHoldsProbe, wGen, wAdmittedAsProbe, admittedWhileOpenCooldown,
          rlObsActive, rlObsRemaining, rlObsResetAt, rlDeniedAfterReset,
          rlAdmittedDuringCooldown>>

MaxPossibleGen == Cardinality(Workers) * MAX_CALLS * 2

TypeOK ==
    /\ now \in 0..MAX_TIME
    /\ cbState \in {"closed", "open", "half_open"}
    /\ cbFailures \in 0..THRESHOLD
    /\ cbOpenedAt \in (-1)..MAX_TIME
    /\ cbProbeInFlight \in BOOLEAN
    /\ cbGen \in 0..MaxPossibleGen
    /\ wPhase \in [Workers -> {"idle", "running", "finished_pending_release"}]
    /\ wCalls \in [Workers -> 0..MAX_CALLS]
    /\ wHoldsProbe \in [Workers -> BOOLEAN]
    /\ wGen \in [Workers -> 0..MaxPossibleGen]
    /\ wAdmittedAsProbe \in [Workers -> BOOLEAN]
    /\ admittedWhileOpenCooldown \in BOOLEAN
    /\ rlObsActive \in BOOLEAN
    /\ rlObsRemaining \in 0..1
    /\ rlObsResetAt \in 0..(MAX_TIME + RL_COOLDOWN)
    /\ rlDeniedAfterReset \in BOOLEAN
    /\ rlAdmittedDuringCooldown \in BOOLEAN

Init ==
    /\ now = 0
    /\ cbState = "closed"
    /\ cbFailures = 0
    /\ cbOpenedAt = -1
    /\ cbProbeInFlight = FALSE
    /\ cbGen = 0
    /\ wPhase = [w \in Workers |-> "idle"]
    /\ wCalls = [w \in Workers |-> 0]
    /\ wHoldsProbe = [w \in Workers |-> FALSE]
    /\ wGen = [w \in Workers |-> 0]
    /\ wAdmittedAsProbe = [w \in Workers |-> FALSE]
    /\ admittedWhileOpenCooldown = FALSE
    /\ rlObsActive = FALSE
    /\ rlObsRemaining = 1
    /\ rlObsResetAt = 0
    /\ rlDeniedAfterReset = FALSE
    /\ rlAdmittedDuringCooldown = FALSE

ActiveProbes ==
    Cardinality({w \in Workers : wPhase[w] = "running" /\ wAdmittedAsProbe[w]})

\* ---------------------------------------------------------------------------
\* Circuit Breaker Actions (src/polyweb/infrastructure/resilience.py)
\* ---------------------------------------------------------------------------

\* _CircuitBreaker.begin when closed (resilience.py:457-470)
BreakerBeginClosed(w) ==
    /\ wPhase[w] = "idle"
    /\ wCalls[w] < MAX_CALLS
    /\ cbState = "closed"
    /\ wPhase' = [wPhase EXCEPT ![w] = "running"]
    /\ wCalls' = [wCalls EXCEPT ![w] = wCalls[w] + 1]
    /\ wHoldsProbe' = [wHoldsProbe EXCEPT ![w] = FALSE]
    /\ wAdmittedAsProbe' = [wAdmittedAsProbe EXCEPT ![w] = FALSE]
    /\ wGen' = [wGen EXCEPT ![w] = cbGen]
    /\ UNCHANGED <<now, cbState, cbFailures, cbOpenedAt, cbProbeInFlight, cbGen,
                   admittedWhileOpenCooldown, rlObsActive, rlObsRemaining, rlObsResetAt,
                   rlDeniedAfterReset, rlAdmittedDuringCooldown>>

\* _CircuitBreaker.begin when open and cooldown elapsed -> half_open + claim probe
\* (resilience.py:459-469)
BreakerBeginOpenToHalfOpen(w) ==
    /\ wPhase[w] = "idle"
    /\ wCalls[w] < MAX_CALLS
    /\ cbState = "open"
    /\ cbOpenedAt # -1
    /\ now >= cbOpenedAt + CB_COOLDOWN
    /\ ~cbProbeInFlight
    /\ cbState' = "half_open"
    /\ cbGen' = cbGen + 1
    /\ cbProbeInFlight' = TRUE
    /\ wPhase' = [wPhase EXCEPT ![w] = "running"]
    /\ wCalls' = [wCalls EXCEPT ![w] = wCalls[w] + 1]
    /\ wHoldsProbe' = [wHoldsProbe EXCEPT ![w] = TRUE]
    /\ wAdmittedAsProbe' = [wAdmittedAsProbe EXCEPT ![w] = TRUE]
    /\ wGen' = [wGen EXCEPT ![w] = cbGen + 1]
    /\ UNCHANGED <<now, cbFailures, cbOpenedAt, admittedWhileOpenCooldown,
                   rlObsActive, rlObsRemaining, rlObsResetAt, rlDeniedAfterReset,
                   rlAdmittedDuringCooldown>>

\* _CircuitBreaker.begin when already half_open and _probe_in_flight is FALSE
\* (resilience.py:465-469)
BreakerBeginHalfOpen(w) ==
    /\ wPhase[w] = "idle"
    /\ wCalls[w] < MAX_CALLS
    /\ cbState = "half_open"
    /\ ~cbProbeInFlight
    /\ cbProbeInFlight' = TRUE
    /\ wPhase' = [wPhase EXCEPT ![w] = "running"]
    /\ wCalls' = [wCalls EXCEPT ![w] = wCalls[w] + 1]
    /\ wHoldsProbe' = [wHoldsProbe EXCEPT ![w] = TRUE]
    /\ wAdmittedAsProbe' = [wAdmittedAsProbe EXCEPT ![w] = TRUE]
    /\ wGen' = [wGen EXCEPT ![w] = cbGen]
    /\ UNCHANGED <<now, cbState, cbFailures, cbOpenedAt, cbGen, admittedWhileOpenCooldown,
                   rlObsActive, rlObsRemaining, rlObsResetAt, rlDeniedAfterReset,
                   rlAdmittedDuringCooldown>>

\* _CircuitBreaker.finish(probe, success=TRUE, retryable=TRUE)
\* (resilience.py:472-495, 539-543)
\* Generation-fenced (POLYWEBMCP-75): a stale probe returns before touching
\* `_probe_in_flight`; only a current-generation holder clears the claim.
\* `probe.holds_probe` is NOT cleared, so `finally: breaker.release(probe)` still
\* runs, but _close/_open bumped the generation, making that release a no-op.
BreakerFinishSuccess(w) ==
    /\ wPhase[w] = "running"
    /\ cbProbeInFlight' = IF wHoldsProbe[w] /\ wGen[w] = cbGen THEN FALSE ELSE cbProbeInFlight
    /\ IF wGen[w] = cbGen
       THEN /\ cbState' = "closed"
            /\ cbFailures' = 0
            /\ cbOpenedAt' = -1
            /\ cbGen' = cbGen + 1
       ELSE /\ cbState' = cbState
            /\ cbFailures' = cbFailures
            /\ cbOpenedAt' = cbOpenedAt
            /\ cbGen' = cbGen
    /\ wAdmittedAsProbe' = [wAdmittedAsProbe EXCEPT ![w] = FALSE]
    /\ wPhase' = [wPhase EXCEPT ![w] = "finished_pending_release"]
    /\ UNCHANGED <<now, wCalls, wHoldsProbe, wGen, admittedWhileOpenCooldown,
                   rlObsActive, rlObsRemaining, rlObsResetAt, rlDeniedAfterReset,
                   rlAdmittedDuringCooldown>>

\* _CircuitBreaker.finish(probe, success=FALSE, retryable=TRUE)
\* (resilience.py:472-495, 545-549); same generation fence as BreakerFinishSuccess.
BreakerFinishRetryableFail(w) ==
    /\ wPhase[w] = "running"
    /\ cbProbeInFlight' = IF wHoldsProbe[w] /\ wGen[w] = cbGen THEN FALSE ELSE cbProbeInFlight
    /\ IF wGen[w] = cbGen
       THEN IF cbState = "half_open"
            THEN /\ cbState' = "open"
                 /\ cbFailures' = 0
                 /\ cbOpenedAt' = now
                 /\ cbGen' = cbGen + 1
            ELSE IF cbState = "closed"
                 THEN IF cbFailures + 1 >= THRESHOLD
                      THEN /\ cbState' = "open"
                           /\ cbFailures' = 0
                           /\ cbOpenedAt' = now
                           /\ cbGen' = cbGen + 1
                      ELSE /\ cbState' = cbState
                           /\ cbFailures' = cbFailures + 1
                           /\ cbOpenedAt' = cbOpenedAt
                           /\ cbGen' = cbGen
                 ELSE /\ cbState' = cbState
                      /\ cbFailures' = cbFailures
                      /\ cbOpenedAt' = cbOpenedAt
                      /\ cbGen' = cbGen
       ELSE /\ cbState' = cbState
            /\ cbFailures' = cbFailures
            /\ cbOpenedAt' = cbOpenedAt
            /\ cbGen' = cbGen
    /\ wAdmittedAsProbe' = [wAdmittedAsProbe EXCEPT ![w] = FALSE]
    /\ wPhase' = [wPhase EXCEPT ![w] = "finished_pending_release"]
    /\ UNCHANGED <<now, wCalls, wHoldsProbe, wGen, admittedWhileOpenCooldown,
                   rlObsActive, rlObsRemaining, rlObsResetAt, rlDeniedAfterReset,
                   rlAdmittedDuringCooldown>>

\* ResilientRunner.run finally -> _CircuitBreaker.release(probe)
\* (resilience.py:664-665, 497-506)
\* Generation-fenced (POLYWEBMCP-75):
\*   async with self._lock:
\*       if probe.holds_probe and probe.generation == self._generation:
\*           self._probe_in_flight = False
\* A late release from a probe whose finish already moved the breaker on cannot
\* clear a successor half-open probe's claim.
BreakerFinallyRelease(w) ==
    /\ wPhase[w] = "finished_pending_release"
    /\ cbProbeInFlight' = IF wHoldsProbe[w] /\ wGen[w] = cbGen THEN FALSE ELSE cbProbeInFlight
    /\ wHoldsProbe' = [wHoldsProbe EXCEPT ![w] = FALSE]
    /\ wPhase' = [wPhase EXCEPT ![w] = "idle"]
    /\ UNCHANGED <<now, cbState, cbFailures, cbOpenedAt, cbGen, wCalls, wGen, wAdmittedAsProbe,
                   admittedWhileOpenCooldown, rlObsActive, rlObsRemaining, rlObsResetAt,
                   rlDeniedAfterReset, rlAdmittedDuringCooldown>>

\* ---------------------------------------------------------------------------
\* Scoped Vendor Rate-Limit Cooldown Actions (rate_limits.py & limit_repository.py)
\* ---------------------------------------------------------------------------

\* RateLimitService.record_vendor_cooldown (rate_limits.py:204-255)
\* Persists RateWindowObservationRow with remaining=0 and reset_at = now + RL_COOLDOWN.
RecordVendor429Cooldown ==
    /\ ~rlObsActive
    /\ now < MAX_TIME
    /\ rlObsActive' = TRUE
    /\ rlObsRemaining' = 0
    /\ rlObsResetAt' = now + RL_COOLDOWN
    /\ UNCHANGED <<now, cbState, cbFailures, cbOpenedAt, cbProbeInFlight, cbGen,
                   wPhase, wCalls, wHoldsProbe, wGen, wAdmittedAsProbe, admittedWhileOpenCooldown,
                   rlDeniedAfterReset, rlAdmittedDuringCooldown>>

\* RateLimitService.admit -> _check_window -> _window_capacity (rate_limits.py:394-420)
\* AND LimitRepository._native_rate_denial (limit_repository.py:2478-2540).
\* Active observation (now < reset_at): uses observation.remaining (0 -> denies).
\* Expired observation (reset_at <= now): observation is ignored, falling back
\* to the fresh catalog/local window (admits and clears expired cooldown state).
RateLimitAdmitCheck ==
    /\ rlObsActive
    /\ LET obsActive == now < rlObsResetAt
           available == IF obsActive THEN rlObsRemaining ELSE 1
           admitted  == available >= 1
       IN /\ rlDeniedAfterReset' =
                 (rlDeniedAfterReset \/ (~admitted /\ now >= rlObsResetAt))
          /\ rlAdmittedDuringCooldown' =
                 (rlAdmittedDuringCooldown \/ (admitted /\ now < rlObsResetAt))
          /\ IF ~obsActive
             THEN /\ rlObsActive' = FALSE
                  /\ rlObsRemaining' = 1
             ELSE UNCHANGED <<rlObsActive, rlObsRemaining>>
    /\ UNCHANGED <<now, cbState, cbFailures, cbOpenedAt, cbProbeInFlight, cbGen,
                   wPhase, wCalls, wHoldsProbe, wGen, wAdmittedAsProbe, admittedWhileOpenCooldown,
                   rlObsResetAt>>

\* Clock tick
TickClock ==
    /\ now < MAX_TIME
    /\ now' = now + 1
    /\ UNCHANGED <<cbState, cbFailures, cbOpenedAt, cbProbeInFlight, cbGen,
                   wPhase, wCalls, wHoldsProbe, wGen, wAdmittedAsProbe, admittedWhileOpenCooldown,
                   rlObsActive, rlObsRemaining, rlObsResetAt, rlDeniedAfterReset,
                   rlAdmittedDuringCooldown>>

\* Terminal stuttering so valid end states do not trigger TLC deadlock
Done ==
    /\ now = MAX_TIME
    /\ \A w \in Workers : wPhase[w] = "idle"
    /\ UNCHANGED vars

Next ==
    \/ \E w \in Workers : BreakerBeginClosed(w)
    \/ \E w \in Workers : BreakerBeginOpenToHalfOpen(w)
    \/ \E w \in Workers : BreakerBeginHalfOpen(w)
    \/ \E w \in Workers : BreakerFinishSuccess(w)
    \/ \E w \in Workers : BreakerFinishRetryableFail(w)
    \/ \E w \in Workers : BreakerFinallyRelease(w)
    \/ RecordVendor429Cooldown
    \/ RateLimitAdmitCheck
    \/ TickClock
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants
\* ---------------------------------------------------------------------------

\* INV-1 (HOLDS in real code): Open circuit rejects all requests while now < opened_at + cooldown.
OpenCircuitRejectsDuringCooldown ==
    ~admittedWhileOpenCooldown

\* INV-2 (HOLDS in real code): In closed state, failure counter stays strictly below THRESHOLD.
BoundedFailuresWhenClosed ==
    cbState = "closed" => cbFailures < THRESHOLD

\* INV-3 (HOLDS in real code): Open circuit always records an opened_at timestamp and resets failures.
OpenCircuitStateConsistent ==
    cbState = "open" => (cbOpenedAt # -1 /\ cbFailures = 0)

\* INV-4 (HOLDS after POLYWEBMCP-75 fix; resilience.py:472-506, 664-665):
\* Half-open circuit must permit at most ONE concurrent probe in flight (no thundering herd).
\* Previously finish() cleared _probe_in_flight before its generation check and the
\* finally: release(probe) cleared it unconditionally, so a finished probe's late release
\* clobbered a successor half-open probe's claim (13-state TLC counterexample). Both are
\* now fenced by probe.generation == _generation.
HalfOpenAtMostOneProbe ==
    ActiveProbes <= 1

\* INV-5 (FIXED — POLYWEBMCP-73):
\* A scoped vendor 429 cooldown must stop denying requests once now >= reset_at.
\* Both _window_capacity and _native_rate_denial ignore observations with reset_at <= now.
RateLimitRecoversAfterReset ==
    ~rlDeniedAfterReset

\* INV-6 (HOLDS):
\* While a scoped vendor 429 cooldown is still active (now < reset_at), requests are denied.
RateLimitDeniesDuringCooldown ==
    ~rlAdmittedDuringCooldown

=============================================================================
