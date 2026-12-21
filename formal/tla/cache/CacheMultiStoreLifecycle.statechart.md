# CacheMultiStoreLifecycle Statechart

Models Polyweb's concurrent L1 (`exact_search_cache` in SQLite) + L2 (`semantic_vectors` in SQLite or external Qdrant) write, admin pin/unpin (`set_entry_pinned`), async Jev reclassification, in-place `REALTIME` reclassification (`update_exact_classification(category=REALTIME)`), async vector indexing, concurrent overwrite, and delete/eviction lifecycle with monotonic `entry_version` CAS (`TLA-06`) and per-key upsert serialization (`SemanticCacheEngine._key_guard`).

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> jev_pending: PutExactAndSpawn(w, cat) [~l1Pinned, versionSeq++, schedule_index]
    idle --> jev_pending: ScheduleReindex(w) [live cacheable L1 at current l1Version]
    jev_pending --> done: WorkerJevReclassifyDelete(w) [unpinned/stale -> CAS delete L1 & L2 at ver, cat=realtime]
    jev_pending --> embedding: WorkerJevReclassifyDelete(w) [live pinned L1 at ver -> skip L1/L2 delete, keep live cat]
    jev_pending --> embedding: WorkerJevReclassifyUpdate(w, cat) [unpinned CAS update L1 | pinned keep live cat]
    jev_pending --> done: WorkerJevReclassifyUpdate(w, cat) [stale/missing/realtime -> abort]
    jev_pending --> embedding: WorkerSkipClassifier(w) [heuristic or classifier transient error]
    embedding --> locked_precheck: WorkerAcquireKeyLock(w) [_key_guard(cache_key)]
    locked_precheck --> upserting: WorkerPreCheck(w) [L1 live, entry_version = ver, cat != realtime]
    locked_precheck --> done: WorkerPreCheck(w) [stale/deleted/in-place realtime -> release lock & abort]
    upserting --> postcheck: WorkerUpsertVec(w) [upsert_pointer with entry_version = ver]
    postcheck --> done: WorkerPostCheckAndRelease(w) [match & cat != realtime -> keep | else delete_if_version(ver)]
```

## Modeling Assumptions

- **`L1DeleteOrEvict` (SQLite vs Qdrant):** Models synchronous L1+L2 sidecar deletion (`SQLiteCacheStore` deletes `exact_search_cache` and `semantic_vectors` atomically in a single SQLite write transaction). External `QdrantVectorCacheStore` invalidation is best-effort asynchronous via `SemanticCacheEngine.schedule_invalidate` (backed by its own independently bounded background task bucket so indexing bursts cannot drop invalidations).
- **In-place `REALTIME` reclassification (`L1MarkRealtimeInPlace`):** Models `SQLiteCacheStore.update_exact_classification(category=REALTIME)` on an unpinned L1 row at the same `entry_version`, making `l1Category = "realtime"` reachable for active workers in `WorkerPreCheck` and `WorkerPostCheckAndRelease`.
- **Admin pin/unpin (`AdminTogglePin`):** Models `SQLiteCacheStore.set_entry_pinned`, toggling `l1Pinned` on a live L1 row without bumping `entry_version`.

## Invariants Verified by TLC

1. **`VersionMonotonicity`**: `cache_meta.entry_version_seq` increases monotonically; live L1 and L2 `entry_version` values stay within `1..versionSeq`, and L2 never runs ahead of live L1 (`l1Present /\ vecPresent => vecVersion <= l1Version`).
2. **`NoStaleDeleteOfNewerVersion`**: Neither async Jev `"delete"` (`delete_exact_by_key(..., expected_entry_version=ver, include_pinned=False)` + `delete_if_version(entry_id, expected_entry_version=ver)`) nor post-upsert compensation can ever delete a newer `entry_version` in L1 or L2.
3. **`NoStaleOverwriteOfNewerVersion`**: Stale Jev `"update"` calls never mutate a newer L1 entry (`l1Present => l1ClassVer = l1Version`), and stale index workers never overwrite a newer L2 pointer (`vecPresent => vecVersion >= maxVecVer`), even against external Qdrant lacking `update_filter`.
4. **`NoRealtimeLeakIntoL2`**: `REALTIME` entries never appear in L2 (`vecCategory != "realtime"`), and once workers finish post-check compensation, no L1 entry marked `REALTIME` (including in-place reclassification) retains a matching `entry_version` pointer in L2 (`l1Present /\ l1Category = "realtime" /\ vecPresent => vecVersion # l1Version`).
5. **`NoDeletedVersionResurrectedInL2`**: Once background workers are quiescent, no explicitly deleted or evicted `entry_version` remains resurrected in L2.
6. **`PinnedNotDeletedByJev`**: Async Jev `"delete"` and worker compensation never delete a pinned L1 entry (`~l1RemovedPinned`) and never delete the L2 pointer of a live pinned cacheable L1 entry (`~vecRemovedWhileL1Pinned`).

## Paired Mutant (`CacheMultiStoreLifecycleMutant`)

Removes the `expected_entry_version` CAS guard from `WorkerJevReclassifyDelete` so a stale async Jev `"delete"` unconditionally deletes unpinned L1 and L2 regardless of `entry_version`, while keeping `TypeOK` and all six safety invariants identical. TLC kills the mutant on `NoStaleDeleteOfNewerVersion`.
