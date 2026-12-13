# CacheMultiStoreLifecycle Statechart

Models Polyweb's concurrent L1 (`exact_search_cache` in SQLite) + L2 (`semantic_vectors` in SQLite or external Qdrant) write, async Jev reclassification, async vector indexing, concurrent overwrite, and delete/eviction lifecycle with monotonic `entry_version` CAS (`TLA-06`) and per-key upsert serialization (`SemanticCacheEngine._key_guard`).

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> jev_pending: PutExactAndSpawn(w, cat) [versionSeq++, schedule_index]
    jev_pending --> done: WorkerJevReclassifyDelete(w) [CAS delete L1 & L2 if entry_version = ver]
    jev_pending --> embedding: WorkerJevReclassifyUpdate(w, cat) [CAS update L1 if entry_version = ver]
    jev_pending --> done: WorkerJevReclassifyUpdate(w, cat) [stale version -> abort]
    jev_pending --> embedding: WorkerSkipClassifier(w) [heuristic or classifier transient error]
    embedding --> locked_precheck: WorkerAcquireKeyLock(w) [_key_guard(cache_key)]
    locked_precheck --> upserting: WorkerPreCheck(w) [L1 live, entry_version = ver, cat != realtime]
    locked_precheck --> done: WorkerPreCheck(w) [stale/deleted/realtime -> release lock & abort]
    upserting --> postcheck: WorkerUpsertVec(w) [upsert_pointer with entry_version = ver]
    postcheck --> done: WorkerPostCheckAndRelease(w) [match -> keep | stale/deleted -> delete_if_version(ver)]
```

## Invariants Verified by TLC

1. **`VersionMonotonicity`**: `cache_meta.entry_version_seq` increases monotonically; live L1 and L2 `entry_version` values stay within `1..versionSeq`, and L2 never runs ahead of live L1 (`l1Present /\ vecPresent => vecVersion <= l1Version`).
2. **`NoStaleDeleteOfNewerVersion`**: Neither async Jev `"delete"` (`delete_exact_by_key(..., expected_entry_version=ver)` + `delete_if_version(entry_id, expected_entry_version=ver)`) nor post-upsert compensation can ever delete a newer `entry_version` in L1 or L2.
3. **`NoStaleOverwriteOfNewerVersion`**: Stale Jev `"update"` calls never mutate a newer L1 entry (`l1Present => l1ClassVer = l1Version`), and stale index workers never overwrite a newer L2 pointer (`vecPresent => vecVersion >= maxVecVer`), even against external Qdrant lacking `update_filter`.
4. **`NoRealtimeLeakIntoL2`**: `REALTIME` entries (whether skipped at `schedule_index` or reclassified to `REALTIME` / uncacheable by Jev) never appear in L2 (`vecCategory != "realtime"`).
5. **`NoDeletedVersionResurrectedInL2`**: Once background workers are quiescent, no explicitly deleted or evicted `entry_version` remains resurrected in L2.

## Paired Mutant (`CacheMultiStoreLifecycleMutant`)

Removes the `expected_entry_version` CAS guard from `WorkerJevReclassifyDelete` so a stale async Jev `"delete"` unconditionally deletes L1 and L2 regardless of `entry_version`, while keeping `TypeOK` and all five safety invariants identical. TLC kills the mutant on `NoStaleDeleteOfNewerVersion`.
