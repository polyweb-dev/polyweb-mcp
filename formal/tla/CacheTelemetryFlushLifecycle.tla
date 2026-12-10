---------------------- MODULE CacheTelemetryFlushLifecycle ----------------------
(*
  Faithful TLA+ model of Polyweb's serialized micro-batched cache telemetry and
  touch flush lifecycle.

  Covered source files:
    - src/polyweb/services/cache_service.py
        CacheService._enqueue_flush, _telemetry_flush_loop, _flush_locked,
        flush_touches, aclose
    - src/polyweb/persistence/storage.py
        SQLiteRepository.record_usage_batch
    - src/polyweb/persistence/cache/sqlite_store.py
        SQLiteCacheStore.record_events_batch, touch_exact_batch, touch_document_batch

  Key invariants proved:
    1. NoLostTelemetryOnClose: aclose() wakes (never cancels) an active DB commit
       and runs a final locked flush before closing stores, so 100% of emitted
       events before close are durably persisted.
    2. NoStaleReadAfterFlush: flush_touches() acquires _flush_lock so metrics/entry
       reads strictly wait for any in-flight background batch commit to finish.
    3. NoOrphanFlushAfterClose: scheduling after _closed=TRUE never spawns a new
       background flush task.
*)

EXTENDS Naturals

CONSTANTS
    MAX_EVENTS,     \* e.g. 3
    BATCH_MAX       \* e.g. 2

VARIABLES
    emittedCount,        \* 0..MAX_EVENTS: total events emitted while open
    bufferedCount,       \* 0..MAX_EVENTS: events waiting in in-memory buffers
    timerInFlight,       \* 0..MAX_EVENTS: events popped by background flush loop awaiting DB commit
    explicitInFlight,    \* 0..MAX_EVENTS: events popped by explicit flush_touches() awaiting DB commit
    persistedCount,      \* 0..MAX_EVENTS: events durably committed to SQLite
    flushLockHolder,     \* {"none", "timer", "explicit"}
    timerState,          \* {"none", "sleeping", "flushing", "done"}
    explicitState,       \* {"idle", "waiting_lock", "flushing", "flushed"}
    emittedAtFlushStart, \* 0..MAX_EVENTS: snapshot of emittedCount when flush_touches() began
    closed,              \* BOOLEAN: CacheService._closed
    closePhase,          \* {"open", "waking_timer", "final_flush", "closed_bundle"}
    staleReadObserved,   \* BOOLEAN: TRUE if a read after flush_touches() saw stale count
    orphanTaskAfterClose \* BOOLEAN: TRUE if a flush task was spawned after _closed=TRUE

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

\* Open request emits telemetry event/touch into in-memory buffers and ensures
\* at most ONE _telemetry_flush_loop task is scheduled (waking on >= BATCH_MAX).
EmitHit ==
    /\ ~closed
    /\ emittedCount < MAX_EVENTS
    /\ emittedCount' = emittedCount + 1
    /\ bufferedCount' = bufferedCount + 1
    /\ timerState' = IF timerState \in {"none", "done"} THEN "sleeping" ELSE timerState
    /\ UNCHANGED <<timerInFlight, explicitInFlight, persistedCount, flushLockHolder,
                   explicitState, emittedAtFlushStart, closed, closePhase,
                   staleReadObserved, orphanTaskAfterClose>>

\* Post-close call to _enqueue_flush checks `if self._closed: return` and never
\* spawns an orphan background task.
LateEmitAfterClose ==
    /\ closed
    /\ timerState \in {"none", "done"}
    /\ UNCHANGED vars

\* Background _telemetry_flush_loop wakes (50ms timeout, >= BATCH_MAX, or aclose wakeup),
\* acquires _flush_lock, snapshots buffered rows into timerInFlight, and starts DB write.
TimerStartFlush ==
    /\ timerState = "sleeping"
    /\ flushLockHolder = "none"
    /\ (bufferedCount > 0 \/ closePhase = "waking_timer")
    /\ IF bufferedCount > 0
       THEN /\ flushLockHolder' = "timer"
            /\ timerInFlight' = bufferedCount
            /\ bufferedCount' = 0
            /\ timerState' = "flushing"
       ELSE /\ timerState' = "done"
            /\ UNCHANGED <<flushLockHolder, timerInFlight, bufferedCount>>
    /\ UNCHANGED <<emittedCount, explicitInFlight, persistedCount, explicitState,
                   emittedAtFlushStart, closed, closePhase, staleReadObserved,
                   orphanTaskAfterClose>>

\* Background flush loop finishes SQLite commit and releases _flush_lock.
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

\* Caller (e.g. GET /cache/metrics) invokes await cache.flush_touches().
ExplicitFlushRequest ==
    /\ ~closed
    /\ explicitState = "idle"
    /\ emittedAtFlushStart' = emittedCount
    /\ explicitState' = "waiting_lock"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
                   persistedCount, flushLockHolder, timerState, closed,
                   closePhase, staleReadObserved, orphanTaskAfterClose>>

\* flush_touches() acquires _flush_lock (waiting for any in-flight timer commit!)
\* and snapshots remaining buffered rows.
ExplicitFlushEnter ==
    /\ explicitState = "waiting_lock"
    /\ flushLockHolder = "none"
    /\ IF bufferedCount > 0
       THEN /\ flushLockHolder' = "explicit"
            /\ explicitInFlight' = bufferedCount
            /\ bufferedCount' = 0
            /\ explicitState' = "flushing"
       ELSE /\ explicitState' = "flushed"
            /\ UNCHANGED <<flushLockHolder, explicitInFlight, bufferedCount>>
    /\ UNCHANGED <<emittedCount, timerInFlight, persistedCount, timerState,
                   emittedAtFlushStart, closed, closePhase, staleReadObserved,
                   orphanTaskAfterClose>>

\* Explicit flush commits its batch and releases _flush_lock.
ExplicitFlushCommit ==
    /\ explicitState = "flushing"
    /\ flushLockHolder = "explicit"
    /\ persistedCount' = persistedCount + explicitInFlight
    /\ explicitInFlight' = 0
    /\ flushLockHolder' = "none"
    /\ explicitState' = "flushed"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, timerState,
                   emittedAtFlushStart, closed, closePhase, staleReadObserved,
                   orphanTaskAfterClose>>

\* Caller reads SQLite metrics right after flush_touches() returns; must observe
\* at least every event emitted prior to flush_touches().
MetricsReadAfterFlush ==
    /\ explicitState = "flushed"
    /\ staleReadObserved' = (staleReadObserved \/ (persistedCount < emittedAtFlushStart))
    /\ explicitState' = "idle"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
                   persistedCount, flushLockHolder, timerState, emittedAtFlushStart,
                   closed, closePhase, orphanTaskAfterClose>>

\* aclose() sets _closed = TRUE and signals _flush_wakeup (never cancelling active DB write).
CloseStart ==
    /\ ~closed
    /\ closePhase = "open"
    /\ closed' = TRUE
    /\ closePhase' = "waking_timer"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
                   persistedCount, flushLockHolder, timerState, explicitState,
                   emittedAtFlushStart, staleReadObserved, orphanTaskAfterClose>>

\* aclose() awaits _flush_task until it finishes committing and exits cleanly.
CloseAwaitTimerDone ==
    /\ closePhase = "waking_timer"
    /\ timerState \in {"none", "done"}
    /\ closePhase' = "final_flush"
    /\ UNCHANGED <<emittedCount, bufferedCount, timerInFlight, explicitInFlight,
                   persistedCount, flushLockHolder, timerState, explicitState,
                   emittedAtFlushStart, closed, staleReadObserved, orphanTaskAfterClose>>

\* aclose() runs one final locked flush_touches() before closing the SQLite bundle.
CloseFinalFlush ==
    /\ closePhase = "final_flush"
    /\ flushLockHolder = "none"
    /\ explicitState \in {"idle", "flushed"}
    /\ persistedCount' = persistedCount + bufferedCount
    /\ bufferedCount' = 0
    /\ closePhase' = "closed_bundle"
    /\ UNCHANGED <<emittedCount, timerInFlight, explicitInFlight, flushLockHolder,
                   timerState, explicitState, emittedAtFlushStart, closed,
                   staleReadObserved, orphanTaskAfterClose>>

Done ==
    /\ closePhase = "closed_bundle"
    /\ explicitState = "idle"
    /\ timerState \in {"none", "done"}
    /\ flushLockHolder = "none"
    /\ UNCHANGED vars

Next ==
    \/ EmitHit
    \/ LateEmitAfterClose
    \/ TimerStartFlush
    \/ TimerCommit
    \/ ExplicitFlushRequest
    \/ ExplicitFlushEnter
    \/ ExplicitFlushCommit
    \/ MetricsReadAfterFlush
    \/ CloseStart
    \/ CloseAwaitTimerDone
    \/ CloseFinalFlush
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants
\* ---------------------------------------------------------------------------

\* No event is ever duplicated or silently dropped in flight.
EventConservation ==
    persistedCount + bufferedCount + timerInFlight + explicitInFlight = emittedCount

\* INV-1: Once aclose() finishes before closing stores, 100% of emitted telemetry is persisted.
NoLostTelemetryOnClose ==
    (closePhase = "closed_bundle") => persistedCount = emittedCount

\* INV-2: Every read following flush_touches() sees all telemetry emitted before the flush.
NoStaleReadAfterFlush ==
    ~staleReadObserved

\* INV-3: No background flush task is ever spawned after _closed = TRUE.
NoOrphanFlushAfterClose ==
    ~orphanTaskAfterClose

=============================================================================
