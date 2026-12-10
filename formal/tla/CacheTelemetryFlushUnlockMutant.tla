-------------------- MODULE CacheTelemetryFlushUnlockMutant --------------------
(*
  Paired mutant of CacheTelemetryFlushLifecycle modeling the pre-fix flush_touches()
  bug: flush_touches() omits _flush_lock, sees empty buffers while the background
  flush task still holds an uncommitted popped batch, and returns immediately so
  the caller's subsequent metrics read observes stale counts.

  Expected TLC result: VIOLATES NoStaleReadAfterFlush.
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

ExplicitFlushRequest ==
    /\ ~closed
    /\ explicitState = "idle"
    /\ emittedAtFlushStart' = emittedCount
    /\ explicitState' = "waiting_lock"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
                   persistedCount, flushLockHolder, timerState, closed,
                   closePhase, staleReadObserved, orphanTaskAfterClose>>

\* MUTATION: omit `flushLockHolder = "none"` guard so flush_touches() returns
\* immediately on empty buffers while timerInFlight is still uncommitted!
ExplicitFlushEnterUnlocked ==
    /\ explicitState = "waiting_lock"
    /\ IF bufferedCount > 0
       THEN /\ explicitInFlight' = bufferedCount
            /\ bufferedCount' = 0
            /\ explicitState' = "flushing"
       ELSE /\ explicitState' = "flushed"
            /\ UNCHANGED <<explicitInFlight, bufferedCount>>
    /\ UNCHANGED <<emittedCount, timerInFlight, persistedCount, flushLockHolder,
                   timerState, emittedAtFlushStart, closed, closePhase,
                   staleReadObserved, orphanTaskAfterClose>>

ExplicitFlushCommit ==
    /\ explicitState = "flushing"
    /\ persistedCount' = persistedCount + explicitInFlight
    /\ explicitInFlight' = 0
    /\ explicitState' = "flushed"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, flushLockHolder,
                   timerState, emittedAtFlushStart, closed, closePhase,
                   staleReadObserved, orphanTaskAfterClose>>

MetricsReadAfterFlush ==
    /\ explicitState = "flushed"
    /\ staleReadObserved' = (staleReadObserved \/ (persistedCount < emittedAtFlushStart))
    /\ explicitState' = "idle"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
                   persistedCount, flushLockHolder, timerState, emittedAtFlushStart,
                   closed, closePhase, orphanTaskAfterClose>>

Done ==
    /\ staleReadObserved
    /\ UNCHANGED vars

Next ==
    \/ EmitHit
    \/ TimerStartFlush
    \/ TimerCommit
    \/ ExplicitFlushRequest
    \/ ExplicitFlushEnterUnlocked
    \/ ExplicitFlushCommit
    \/ MetricsReadAfterFlush
    \/ Done

Spec == Init /\ [][Next]_vars

NoStaleReadAfterFlush ==
    ~staleReadObserved

=============================================================================
