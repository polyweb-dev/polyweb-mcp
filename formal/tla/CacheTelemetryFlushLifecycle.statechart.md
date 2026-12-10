# CacheTelemetryFlushLifecycle Statechart

Covers `src/polyweb/services/cache_service.py` (`_enqueue_flush`, `_telemetry_flush_loop`, `_flush_locked`, `flush_touches`, `aclose`), `src/polyweb/persistence/storage.py` (`SQLiteRepository.record_usage_batch`), and `src/polyweb/persistence/cache/sqlite_store.py` (`record_events_batch`, `touch_exact_batch`, `touch_document_batch`).

```mermaid
stateDiagram-v2
    [*] --> OpenIdle
    OpenIdle --> TimerSleeping : EmitHit (spawn single _telemetry_flush_loop)
    TimerSleeping --> TimerFlushing : TimerStartFlush (acquire _flush_lock, pop buffers)
    TimerFlushing --> TimerSleeping : TimerCommit (new rows arrived)
    TimerFlushing --> TimerDone : TimerCommit (buffers empty)
    TimerSleeping --> TimerDone : TimerStartFlush (buffers already drained)

    OpenIdle --> ExplicitWaiting : ExplicitFlushRequest (GET /cache/metrics)
    ExplicitWaiting --> ExplicitFlushing : ExplicitFlushEnter (wait for _flush_lock)
    ExplicitFlushing --> ExplicitFlushed : ExplicitFlushCommit (release _flush_lock)
    ExplicitFlushed --> OpenIdle : MetricsReadAfterFlush (assert persisted >= emittedAtFlushStart)

    OpenIdle --> CloseWakingTimer : CloseStart (_closed=TRUE, _flush_wakeup.set())
    CloseWakingTimer --> CloseFinalFlush : CloseAwaitTimerDone (never cancel active DB commit!)
    CloseFinalFlush --> ClosedBundle : CloseFinalFlush (locked final drain before bundle.aclose())
    ClosedBundle --> [*]
```

## Proved Invariants

| Invariant | Meaning | Paired Mutant |
|---|---|---|
| `EventConservation` | `persisted + buffered + timerInFlight + explicitInFlight = emitted` | `CacheTelemetryFlushLifecycleMutant` |
| `NoLostTelemetryOnClose` | `closePhase = "closed_bundle" => persistedCount = emittedCount` | `CacheTelemetryFlushLifecycleMutant` (cancels active timer flush mid-write) |
| `NoStaleReadAfterFlush` | Metrics read after `flush_touches()` never observes `persistedCount < emittedAtFlushStart` | `CacheTelemetryFlushUnlockMutant` (omits `_flush_lock` in `ExplicitFlushEnter`) |
| `NoOrphanFlushAfterClose` | Events scheduled after `_closed = TRUE` never spawn an orphan timer task | Guarded by `if self._closed: return` |
