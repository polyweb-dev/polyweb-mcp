# CacheMultiStoreLifecycle Statechart

Models the concurrent lifecycle across L1 (`exact_search_cache` in SQLite), L2 vector store (embedded SQLite `semantic_vectors` or external Qdrant), async classification/embedding workers, admin `pin`/`purge`/`config_swap`, and shutdown drain.

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> reclassifying: WriteL1AndSpawn(w) [l1Version++, preserve pinned]
    reclassifying --> embedding: WorkerReclassify(w) [WHERE created_at = workerVer matches]
    reclassifying --> done: WorkerReclassify(w) [purged or superseded -> abort]
    embedding --> upserting: WorkerEmbedAndPreCheck(w) [exact_entry_matches_version]
    embedding --> done: WorkerEmbedAndPreCheck(w) [purged or superseded -> abort]
    upserting --> postcheck: WorkerUpsertVec(w) [upsert pointer to Qdrant/SQLite]
    postcheck --> done: WorkerPostCheck(w) [match -> keep | mismatch -> delete_by_keys]
```

## Invariants Verified by TLC

1. **`NoOrphanVectorAfterPurge`**: When all workers are quiescent (`idle` or `done`) and `~l1Present`, `~vecPresent` holds across every interleaving of write, purge, and external Qdrant network RTT.
2. **`NoStaleVersionOverwrite`**: `l1Present /\ vecPresent => l1Version >= vecVersion` and `l1Present => l1ClassVersion = l1Version`.
3. **`PinnedPreservedAcrossIndexAndOverwrite`**: Admin-pinned live entries stay pinned across L1 `ON CONFLICT DO UPDATE` overwrites and async indexing.
4. **`NoUseAfterCloseOnConfigSwap`**: Shared `httpx.AsyncClient` stays open across live config swaps and closes only after `CacheService.aclose()` drains all background workers.
