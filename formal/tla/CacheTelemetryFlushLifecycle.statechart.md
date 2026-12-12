# CacheTelemetryFlushLifecycle Statechart

Covers `src/polyweb/services/cache_telemetry.py` (`CacheTelemetryBatcher.record_event`, `record_usage`, `record_exact_touch`, `record_document_touch`, `_enqueue_flush`, `_flush_loop`, `_ensure_drain_task`, `_drain_batch`, `flush`, `aclose`), `src/polyweb/persistence/storage.py` (`SQLiteRepository.record_usage_batch`), and `src/polyweb/persistence/cache/sqlite_store.py` (`record_events_batch`, `touch_exact_batch`, `touch_document_batch`).

```mermaid
stateDiagram-v2
    [*] --> OpenIdle
    OpenIdle --> TimerSleeping : EmitHit (spawn single _flush_loop)
    TimerSleeping --> TimerFlushing : TimerStartFlush (acquire _flush_lock, snapshot buffers)
    TimerFlushing --> TimerSleeping : TimerCommit (new rows arrived)
    TimerFlushing --> TimerDone : TimerCommit (buffers empty)
    TimerSleeping --> TimerDone : TimerStartFlush (buffers already drained)

    OpenIdle --> ExplicitWaiting : ExplicitFlushRequest (caller awaits flush)
    ExplicitWaiting --> ExplicitFlushing : ExplicitFlushEnter (wait for active drain; start batch if below watermark)
    ExplicitFlushing --> ExplicitFlushing : ExplicitFlushCommit (drain up to enqueue watermark)
    ExplicitFlushing --> ExplicitFlushed : ExplicitFlushCommit (watermark reached, release lock, wake idle timer)
    ExplicitFlushed --> OpenIdle : MetricsReadAfterFlush (assert persisted >= emittedAtFlushStart)

    OpenIdle --> CloseWakingTimer : CloseStart (_closed=TRUE, _flush_wakeup.set())
    CloseWakingTimer --> CloseFinalFlush : CloseAwaitTimerDone (never cancel active DB commit!)
    CloseFinalFlush --> ClosedBundle : CloseFinalFlush (locked final drain before closing stores)
    ClosedBundle --> [*]
```

## Proved Invariants

| Invariant | Meaning | Paired Mutant |
|---|---|---|
| `EventConservation` | `persisted + buffered + timerInFlight + explicitInFlight = emitted` | `CacheTelemetryFlushLifecycleMutant` |
| `NoLostTelemetryOnClose` | `closePhase = "closed_bundle" => persistedCount = emittedCount` | `CacheTelemetryFlushLifecycleMutant` (cancels active `_flush_task` mid-write) |
| `NoStaleReadAfterFlush` | Metrics read after `flush()` never observes `persistedCount < emittedAtFlushStart` | `CacheTelemetryFlushUnlockMutant` (omits `_flush_lock` in `ExplicitFlushEnter`) |
| `NoOrphanFlushAfterClose` | `(closePhase \in {"final_flush", "closed_bundle"}) => timerState \in {"none", "done"}` | `CacheTelemetryFlushOrphanMutant` (omits `if self._closed:` in late enqueue) |
