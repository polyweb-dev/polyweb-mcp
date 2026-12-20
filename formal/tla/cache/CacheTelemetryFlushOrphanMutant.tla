------------------- MODULE CacheTelemetryFlushOrphanMutant -------------------
(*
  Paired mutant of CacheTelemetryFlushLifecycle modeling a missing `if self._closed:`
  guard in record_* / _enqueue_flush: a late post-close call respawns a sleeping
  background timer task (`timerState' = "sleeping"`) after aclose() has already
  retired pre-close timer work.

  Expected TLC result: VIOLATES NoOrphanFlushAfterClose.
*)

EXTENDS Naturals

CONSTANTS
    MAX_EVENTS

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
    staleReadObserved

vars == <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
          persistedCount, flushLockHolder, timerState, explicitState,
          emittedAtFlushStart, closed, closePhase, staleReadObserved>>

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

EmitHit ==
    /\ ~closed
    /\ emittedCount < MAX_EVENTS
    /\ emittedCount' = emittedCount + 1
    /\ bufferedCount' = bufferedCount + 1
    /\ timerState' = IF timerState \in {"none", "done"} THEN "sleeping" ELSE timerState
    /\ UNCHANGED <<timerInFlight, explicitInFlight, persistedCount, flushLockHolder,
                   explicitState, emittedAtFlushStart, closed, closePhase,
                   staleReadObserved>>

\* MUTATION: omit `if self._closed:` so post-close record_* spawns an orphan timer task!
LateEmitSpawnsOrphanTask ==
    /\ closed
    /\ timerState \in {"none", "done"}
    /\ timerState' = "sleeping"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
                   persistedCount, flushLockHolder, explicitState,
                   emittedAtFlushStart, closed, closePhase, staleReadObserved>>

TimerStartFlush ==
    /\ timerState = "sleeping"
    /\ flushLockHolder = "none"
    /\ IF bufferedCount > 0
       THEN /\ flushLockHolder' = "timer"
            /\ timerInFlight' = bufferedCount
            /\ bufferedCount' = 0
            /\ timerState' = "flushing"
       ELSE /\ timerState' = "done"
            /\ UNCHANGED <<flushLockHolder, timerInFlight, bufferedCount>>
    /\ UNCHANGED <<emittedCount, explicitInFlight, persistedCount, explicitState,
                   emittedAtFlushStart, closed, closePhase, staleReadObserved>>

TimerCommit ==
    /\ timerState = "flushing"
    /\ flushLockHolder = "timer"
    /\ persistedCount' = persistedCount + timerInFlight
    /\ timerInFlight' = 0
    /\ flushLockHolder' = "none"
    /\ timerState' = IF bufferedCount > 0 THEN "sleeping" ELSE "done"
    /\ UNCHANGED <<emittedCount, bufferedCount, explicitInFlight, explicitState,
                   emittedAtFlushStart, closed, closePhase, staleReadObserved>>

CloseStart ==
    /\ ~closed
    /\ closePhase = "open"
    /\ closed' = TRUE
    /\ closePhase' = "waking_timer"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
                   persistedCount, flushLockHolder, timerState, explicitState,
                   emittedAtFlushStart, staleReadObserved>>

CloseAwaitTimerDone ==
    /\ closePhase = "waking_timer"
    /\ timerState \in {"none", "done"}
    /\ closePhase' = "final_flush"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
                   persistedCount, flushLockHolder, timerState, explicitState,
                   emittedAtFlushStart, closed, staleReadObserved>>

CloseFinalFlush ==
    /\ closePhase = "final_flush"
    /\ flushLockHolder = "none"
    /\ persistedCount' = persistedCount + bufferedCount
    /\ bufferedCount' = 0
    /\ closePhase' = "closed_bundle"
    /\ UNCHANGED <<emittedCount, timerInFlight, explicitInFlight, flushLockHolder,
                   timerState, explicitState, emittedAtFlushStart, closed,
                   staleReadObserved>>

Done ==
    /\ closePhase = "closed_bundle"
    /\ UNCHANGED vars

Next ==
    \/ EmitHit
    \/ LateEmitSpawnsOrphanTask
    \/ TimerStartFlush
    \/ TimerCommit
    \/ CloseStart
    \/ CloseAwaitTimerDone
    \/ CloseFinalFlush
    \/ Done

Spec == Init /\ [][Next]_vars

NoOrphanFlushAfterClose ==
    (closePhase \in {"final_flush", "closed_bundle"}) => timerState \in {"none", "done"}

=============================================================================
