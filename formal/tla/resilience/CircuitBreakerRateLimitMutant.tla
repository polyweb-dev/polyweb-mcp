-------------------- MODULE CircuitBreakerRateLimitMutant --------------------
(*
  MUTATION CHECK for CircuitBreakerRateLimit.

  Deliberately removes the cooldown guard `if now < self._opened_at + self._cooldown: raise CircuitOpenError`
  in _CircuitBreaker.begin (src/polyweb/infrastructure/resilience.py:461-462).

  Expected TLC result: MUST FAIL on invariant `OpenCircuitRejectsDuringCooldown` (proving TLC
  catches requests slipping past an open circuit before cooldown elapses).
*)

EXTENDS Naturals, Integers

CONSTANTS
    Workers,
    CB_COOLDOWN,
    MAX_TIME

VARIABLES
    now,
    cbState,
    cbOpenedAt,
    wPhase,
    admittedWhileOpenCooldown

vars == <<now, cbState, cbOpenedAt, wPhase, admittedWhileOpenCooldown>>

TypeOK ==
    /\ now \in 0..MAX_TIME
    /\ cbState \in {"open", "half_open"}
    /\ cbOpenedAt \in 0..MAX_TIME
    /\ wPhase \in [Workers -> {"idle", "running"}]
    /\ admittedWhileOpenCooldown \in BOOLEAN

Init ==
    /\ now = 0
    /\ cbState = "open"
    /\ cbOpenedAt = 0
    /\ wPhase = [w \in Workers |-> "idle"]
    /\ admittedWhileOpenCooldown = FALSE

\* BROKEN MUTANT: transitions open -> half_open WITHOUT checking now >= cbOpenedAt + CB_COOLDOWN
BreakerBeginMissingCooldownCheck(w) ==
    /\ wPhase[w] = "idle"
    /\ cbState = "open"
    /\ admittedWhileOpenCooldown' =
           (admittedWhileOpenCooldown \/ (now < cbOpenedAt + CB_COOLDOWN))
    /\ cbState' = "half_open"
    /\ wPhase' = [wPhase EXCEPT ![w] = "running"]
    /\ UNCHANGED <<now, cbOpenedAt>>

TickClock ==
    /\ now < MAX_TIME
    /\ now' = now + 1
    /\ UNCHANGED <<cbState, cbOpenedAt, wPhase, admittedWhileOpenCooldown>>

Done ==
    /\ cbState = "half_open"
    /\ UNCHANGED vars

Next ==
    \/ \E w \in Workers : BreakerBeginMissingCooldownCheck(w)
    \/ TickClock
    \/ Done

Spec == Init /\ [][Next]_vars

\* Target invariant that MUST FAIL on this mutant
OpenCircuitRejectsDuringCooldown ==
    ~admittedWhileOpenCooldown

=============================================================================
