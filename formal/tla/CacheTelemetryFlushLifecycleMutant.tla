------------------- MODULE CacheTelemetryFlushLifecycleMutant -------------------
(*
  Paired mutant of CacheTelemetryFlushLifecycle modeling the pre-fix aclose() bug:
  aclose() cancels _telemetry_flush_task while it is mid-write (after popping
  buffers into local variables and before SQLite commits), silently dropping the
  popped batch.

  Expected TLC result: VIOLATES NoLostTelemetryOnClose (and EventConservation).
*)

EXTENDS Naturals

CONSTANTS
    MAX_EVENTS,
    BATCH_MAX

VARIABLES
    emittedCount,
    bufferedCount,
    timerInFlight,
    explicitInFlight,
    persistedCount,
    flushLockHolder,
    timerState,
    explicitState,
    emittedAtFlushStart,
    closed,
    closePhase,
    staleReadObserved,
    orphanTaskAfterClose

vars == <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
          persistedCount, flushLockHolder, timerState, explicitState,
          emittedAtFlushStart, closed, closePhase, staleReadObserved,
          orphanTaskAfterClose>>

TypeOK ==
    /\ emittedCount \in 0..MAX_EVENTS
    /\ bufferedCount \in 0..MAX_EVENTS
    /\ timerInFlight \in 0..MAX_EVENTS
    /\ explicitInFlight \in 0..MAX_EVENTS
    /\ persistedCount \in 0..MAX_EVENTS
    /\ flushLockHolder \in {"none", "timer", "explicit"}
    /\ timerState \in {"none", "sleeping", "flushing", "done"}
    /\ explicitState \in {"idle", "waiting_lock", "flushing", "flushed"}
    /\ emittedAtFlushStart \in 0..MAX_EVENTS
    /\ closed \in BOOLEAN
    /\ closePhase \in {"open", "waking_timer", "final_flush", "closed_bundle"}
    /\ staleReadObserved \in BOOLEAN
    /\ orphanTaskAfterClose \in BOOLEAN

Init ==
    /\ emittedCount = 0
    /\ bufferedCount = 0
    /\ timerInFlight = 0
    /\ explicitInFlight = 0
    /\ persistedCount = 0
    /\ flushLockHolder = "none"
    /\ timerState = "none"
    /\ explicitState = "idle"
    /\ emittedAtFlushStart = 0
    /\ closed = FALSE
    /\ closePhase = "open"
    /\ staleReadObserved = FALSE
    /\ orphanTaskAfterClose = FALSE

EmitHit ==
    /\ ~closed
    /\ emittedCount < MAX_EVENTS
    /\ emittedCount' = emittedCount + 1
    /\ bufferedCount' = bufferedCount + 1
    /\ timerState' = IF timerState \in {"none", "done"} THEN "sleeping" ELSE timerState
    /\ UNCHANGED <<timerInFlight, explicitInFlight, persistedCount, flushLockHolder,
                   explicitState, emittedAtFlushStart, closed, closePhase,
                   staleReadObserved, orphanTaskAfterClose>>

TimerStartFlush ==
    /\ timerState = "sleeping"
    /\ flushLockHolder = "none"
    /\ bufferedCount > 0
    /\ flushLockHolder' = "timer"
    /\ timerInFlight' = bufferedCount
    /\ bufferedCount' = 0
    /\ timerState' = "flushing"
    /\ UNCHANGED <<emittedCount, explicitInFlight, persistedCount, explicitState,
                   emittedAtFlushStart, closed, closePhase, staleReadObserved,
                   orphanTaskAfterClose>>

TimerCommit ==
    /\ timerState = "flushing"
    /\ flushLockHolder = "timer"
    /\ persistedCount' = persistedCount + timerInFlight
    /\ timerInFlight' = 0
    /\ flushLockHolder' = "none"
    /\ timerState' = IF bufferedCount > 0 THEN "sleeping" ELSE "done"
    /\ UNCHANGED <<emittedCount, bufferedCount, explicitInFlight, explicitState,
                   emittedAtFlushStart, closed, closePhase, staleReadObserved,
                   orphanTaskAfterClose>>

CloseStart ==
    /\ ~closed
    /\ closePhase = "open"
    /\ closed' = TRUE
    /\ closePhase' = "waking_timer"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
                   persistedCount, flushLockHolder, timerState, explicitState,
                   emittedAtFlushStart, staleReadObserved, orphanTaskAfterClose>>

\* MUTATION: cancel the active flush task mid-write, dropping timerInFlight!
CloseCancelTimerMidWrite ==
    /\ closePhase = "waking_timer"
    /\ timerState \in {"none", "sleeping", "flushing", "done"}
    /\ timerInFlight' = 0
    /\ flushLockHolder' = IF flushLockHolder = "timer" THEN "none" ELSE flushLockHolder
    /\ timerState' = "done"
    /\ closePhase' = "final_flush"
    /\ UNCHANGED <<emittedCount, bufferedCount, explicitInFlight, persistedCount,
                   explicitState, emittedAtFlushStart, closed, staleReadObserved,
                   orphanTaskAfterClose>>

CloseFinalFlush ==
    /\ closePhase = "final_flush"
    /\ flushLockHolder = "none"
    /\ persistedCount' = persistedCount + bufferedCount
    /\ bufferedCount' = 0
    /\ closePhase' = "closed_bundle"
    /\ UNCHANGED <<emittedCount, timerInFlight, explicitInFlight, flushLockHolder,
                   timerState, explicitState, emittedAtFlushStart, closed,
                   staleReadObserved, orphanTaskAfterClose>>

Done ==
    /\ closePhase = "closed_bundle"
    /\ UNCHANGED vars

Next ==
    \/ EmitHit
    \/ TimerStartFlush
    \/ TimerCommit
    \/ CloseStart
    \/ CloseCancelTimerMidWrite
    \/ CloseFinalFlush
    \/ Done

Spec == Init /\ [][Next]_vars

NoLostTelemetryOnClose ==
    (closePhase = "closed_bundle") => persistedCount = emittedCount

=============================================================================
