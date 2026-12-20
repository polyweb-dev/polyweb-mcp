------------------------ MODULE CacheMultiStoreLifecycle ------------------------
(*
  Faithful TLA+ model of Polyweb's multi-store L1 (SQLite exact_search_cache) +
  L2 (SQLite semantic_vectors or external Qdrant) write, admin pin/unpin, async
  Jev reclassification, in-place REALTIME reclassification, async vector indexing,
  concurrent overwrite, and delete/eviction lifecycle with monotonic entry_version
  CAS (TLA-06).

  Covered source files:
    - src/polyweb/persistence/cache/sqlite_store.py
        SQLiteCacheStore.put_exact (monotonic cache_meta.entry_version_seq, WHERE pinned=0),
        update_exact_classification (WHERE cache_key=? AND pinned=0 AND entry_version=?,
        including in-place REALTIME reclassification deleting semantic_vectors sidecar),
        delete_exact_by_key (WHERE cache_key=? AND (?=1 OR pinned=0) AND entry_version=?).
    - src/polyweb/persistence/cache/sqlite_maintenance.py
        set_entry_pinned (toggles pinned without bumping entry_version).
    - src/polyweb/persistence/cache/sqlite_vec_store.py
        SQLiteVectorCacheStore.upsert_pointer (WHERE excluded.entry_version >= entry_version),
        delete_if_version (WHERE entry_id=? AND entry_version=?).
    - src/polyweb/persistence/cache/qdrant_store.py
        QdrantVectorCacheStore.upsert_pointer (unconditional PUT),
        delete_if_version (has_id + entry_version filter), delete_by_keys.
    - src/polyweb/services/cache_semantic.py
        SemanticCacheEngine.schedule_index (skips REALTIME),
        _reclassify_entry (plan_reclassification_update + versioned delete/update +
        pinned L1/L2 preservation when live.pinned=True),
        _upsert_guarded (_key_guard per-key lock + precheck + upsert + postcheck
        delete_if_version compensation), schedule_invalidate.

  Modeling assumptions:
    - L1DeleteOrEvict models synchronous L1+L2 sidecar deletion (SQLite deletes
      exact_search_cache and semantic_vectors atomically in one write transaction).
      External Qdrant invalidation is best-effort asynchronous via
      schedule_invalidate (bounded independently of indexing bursts).
*)

EXTENDS Naturals, FiniteSets

CONSTANTS
    Workers,    \* {"w1", "w2"}
    MaxVersion  \* 3

CacheableCats == {"semi_static", "dynamic", "evergreen"}
WorkerCats == {"semi_static", "dynamic", "evergreen", "realtime"}
AllCats == {"none", "semi_static", "dynamic", "evergreen", "realtime"}
WorkerPhases == {
    "idle", "jev_pending", "embedding", "locked_precheck",
    "upserting", "postcheck", "done"
}

VARIABLES
    versionSeq,               \* 0..MaxVersion: monotonic cache_meta.entry_version_seq
    l1Present,                \* BOOLEAN: key K currently present in L1 exact_search_cache
    l1Version,                \* 0..MaxVersion: exact_search_cache.entry_version (0 when absent)
    l1Category,               \* AllCats: category stored in L1 ("none" when absent)
    l1ClassVer,               \* 0..MaxVersion: worker version that last wrote L1 category/TTL
    l1Pinned,                 \* BOOLEAN: exact_search_cache.pinned (FALSE when absent)
    vecPresent,               \* BOOLEAN: pointer for key K currently present in L2 vector store
    vecVersion,               \* 0..MaxVersion: entry_version of pointer in L2 (0 when absent)
    vecCategory,              \* AllCats: category of pointer in L2 ("none" when absent)
    maxVecVer,                \* 0..MaxVersion: highest entry_version ever written to L2 for key K
    keyLockHolder,            \* Workers \cup {"none"}: SemanticCacheEngine._key_guard(K)
    workerPhase,              \* [Workers -> WorkerPhases]
    workerVer,                \* [Workers -> 0..MaxVersion]: entry_version captured at schedule_index
    workerCat,                \* [Workers -> WorkerCats]: category carried by background worker
    deletedVersions,          \* SUBSET (1..MaxVersion): versions explicitly deleted/evicted
    l1RemovedByVer,           \* 0..MaxVersion: workerVer of last worker L1 delete (0 = none/admin)
    l1RemovedTargetVer,       \* 0..MaxVersion: l1Version actually deleted by last worker L1 delete
    l1RemovedPinned,          \* BOOLEAN: TRUE iff a worker deleted a pinned L1 entry
    vecRemovedByVer,          \* 0..MaxVersion: workerVer of last worker L2 delete (0 = none/admin)
    vecRemovedTargetVer,      \* 0..MaxVersion: vecVersion actually deleted by last worker L2 delete
    vecRemovedWhileL1Pinned   \* BOOLEAN: TRUE iff a worker deleted L2 of a live pinned cacheable L1

vars == <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
          vecPresent, vecVersion, vecCategory, maxVecVer,
          keyLockHolder, workerPhase, workerVer, workerCat,
          deletedVersions, l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
          vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

TypeOK ==
    /\ versionSeq \in 0..MaxVersion
    /\ l1Present \in BOOLEAN
    /\ l1Version \in 0..MaxVersion
    /\ l1Category \in AllCats
    /\ l1ClassVer \in 0..MaxVersion
    /\ l1Pinned \in BOOLEAN
    /\ (~l1Present => ~l1Pinned)
    /\ vecPresent \in BOOLEAN
    /\ vecVersion \in 0..MaxVersion
    /\ vecCategory \in AllCats
    /\ maxVecVer \in 0..MaxVersion
    /\ keyLockHolder \in Workers \cup {"none"}
    /\ workerPhase \in [Workers -> WorkerPhases]
    /\ workerVer \in [Workers -> 0..MaxVersion]
    /\ workerCat \in [Workers -> WorkerCats]
    /\ deletedVersions \subseteq (1..MaxVersion)
    /\ l1RemovedByVer \in 0..MaxVersion
    /\ l1RemovedTargetVer \in 0..MaxVersion
    /\ l1RemovedPinned \in BOOLEAN
    /\ vecRemovedByVer \in 0..MaxVersion
    /\ vecRemovedTargetVer \in 0..MaxVersion
    /\ vecRemovedWhileL1Pinned \in BOOLEAN

Init ==
    /\ versionSeq = 0
    /\ l1Present = FALSE
    /\ l1Version = 0
    /\ l1Category = "none"
    /\ l1ClassVer = 0
    /\ l1Pinned = FALSE
    /\ vecPresent = FALSE
    /\ vecVersion = 0
    /\ vecCategory = "none"
    /\ maxVecVer = 0
    /\ keyLockHolder = "none"
    /\ workerPhase = [w \in Workers |-> "idle"]
    /\ workerVer = [w \in Workers |-> 0]
    /\ workerCat = [w \in Workers |-> "semi_static"]
    /\ deletedVersions = {}
    /\ l1RemovedByVer = 0
    /\ l1RemovedTargetVer = 0
    /\ l1RemovedPinned = FALSE
    /\ vecRemovedByVer = 0
    /\ vecRemovedTargetVer = 0
    /\ vecRemovedWhileL1Pinned = FALSE

\* CacheService._write_search writes a cacheable L1 entry (WHERE pinned=0, bumping
\* entry_version_seq) and schedules an idle background index/reclassify worker via
\* schedule_index. Leaves external L2 untouched until async indexing runs.
PutExactAndSpawn(w, cat) ==
    /\ workerPhase[w] = "idle"
    /\ versionSeq < MaxVersion
    /\ ~l1Pinned
    /\ cat \in {"semi_static", "dynamic"}
    /\ LET nextVer == versionSeq + 1 IN
       /\ versionSeq' = nextVer
       /\ l1Present' = TRUE
       /\ l1Version' = nextVer
       /\ l1Category' = cat
       /\ l1ClassVer' = nextVer
       /\ l1Pinned' = FALSE
       /\ workerPhase' = [workerPhase EXCEPT ![w] = "jev_pending"]
       /\ workerVer' = [workerVer EXCEPT ![w] = nextVer]
       /\ workerCat' = [workerCat EXCEPT ![w] = cat]
       /\ UNCHANGED <<vecPresent, vecVersion, vecCategory, maxVecVer,
                      keyLockHolder, deletedVersions,
                      l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                      vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

\* A background worker is scheduled for the current live cacheable L1 entry without
\* bumping versionSeq (e.g. concurrent re-index / retry at the same entry_version).
ScheduleReindex(w) ==
    /\ workerPhase[w] = "idle"
    /\ l1Present
    /\ l1Category \in CacheableCats
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "jev_pending"]
    /\ workerVer' = [workerVer EXCEPT ![w] = l1Version]
    /\ workerCat' = [workerCat EXCEPT ![w] = l1Category]
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   keyLockHolder, deletedVersions,
                   l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                   vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

\* Concurrent L1 overwrite (WHERE pinned=0; e.g. when background queue is full or a
\* REALTIME entry is written, which schedule_index skips). Bumps entry_version_seq.
L1OverwriteWithoutWorker(cat) ==
    /\ versionSeq < MaxVersion
    /\ ~l1Pinned
    /\ cat \in {"semi_static", "dynamic", "realtime"}
    /\ LET nextVer == versionSeq + 1 IN
       /\ versionSeq' = nextVer
       /\ l1Present' = TRUE
       /\ l1Version' = nextVer
       /\ l1Category' = cat
       /\ l1ClassVer' = nextVer
       /\ l1Pinned' = FALSE
       /\ UNCHANGED <<vecPresent, vecVersion, vecCategory, maxVecVer,
                      keyLockHolder, workerPhase, workerVer, workerCat,
                      deletedVersions, l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                      vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

\* Admin pin/unpin (SQLiteCacheStore.set_entry_pinned) toggles l1Pinned on a live L1
\* entry without bumping entry_version.
AdminTogglePin ==
    /\ l1Present
    /\ l1Pinned' = ~l1Pinned
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   keyLockHolder, workerPhase, workerVer, workerCat,
                   deletedVersions, l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                   vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

\* In-place L1 reclassification to REALTIME at the SAME entry_version (matches
\* SQLiteCacheStore.update_exact_classification(category=REALTIME) WHERE pinned=0,
\* which also deletes semantic_vectors sidecar). Makes l1Category="realtime"
\* reachable for active workers in locked_precheck and postcheck!
L1MarkRealtimeInPlace ==
    /\ l1Present
    /\ ~l1Pinned
    /\ l1Category \in CacheableCats
    /\ l1Category' = "realtime"
    /\ IF vecPresent /\ vecVersion = l1Version
       THEN /\ vecPresent' = FALSE
            /\ vecVersion' = 0
            /\ vecCategory' = "none"
       ELSE UNCHANGED <<vecPresent, vecVersion, vecCategory>>
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1ClassVer, l1Pinned,
                   maxVecVer, keyLockHolder, workerPhase, workerVer, workerCat,
                   deletedVersions, l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                   vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

\* Admin delete (include_pinned=True) or TTL/LRU eviction removes L1 and synchronously
\* deletes the SQLite L2 sidecar (external Qdrant invalidation is best-effort async).
L1DeleteOrEvict ==
    /\ l1Present
    /\ deletedVersions' = deletedVersions \cup {l1Version}
    /\ l1Present' = FALSE
    /\ l1Version' = 0
    /\ l1Category' = "none"
    /\ l1ClassVer' = 0
    /\ l1Pinned' = FALSE
    /\ vecPresent' = FALSE
    /\ vecVersion' = 0
    /\ vecCategory' = "none"
    /\ l1RemovedByVer' = 0
    /\ l1RemovedTargetVer' = 0
    /\ l1RemovedPinned' = FALSE
    /\ vecRemovedByVer' = 0
    /\ vecRemovedTargetVer' = 0
    /\ vecRemovedWhileL1Pinned' = FALSE
    /\ UNCHANGED <<versionSeq, maxVecVer, keyLockHolder,
                   workerPhase, workerVer, workerCat>>

\* Async Jev classifier returns action="delete" (REALTIME / PII / not_cacheable):
\* executes delete_exact_by_key(..., expected_entry_version=ver, include_pinned=False).
\* If protected by l1Pinned on a live cacheable row at ver, skips L2 deletion and
\* continues indexing with live L1 metadata (M2). Otherwise cleans up L2 at ver only.
WorkerJevReclassifyDelete(w) ==
    /\ workerPhase[w] = "jev_pending"
    /\ LET v == workerVer[w] IN
       IF l1Present /\ l1Version = v /\ l1Pinned /\ l1Category # "realtime"
       THEN /\ workerCat' = [workerCat EXCEPT ![w] = l1Category]
            /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
            /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
                           vecPresent, vecVersion, vecCategory, maxVecVer,
                           keyLockHolder, workerVer, deletedVersions,
                           l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                           vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>
       ELSE /\ IF l1Present /\ l1Version = v /\ ~l1Pinned
               THEN /\ l1Present' = FALSE
                    /\ l1Version' = 0
                    /\ l1Category' = "none"
                    /\ l1ClassVer' = 0
                    /\ l1Pinned' = FALSE
                    /\ l1RemovedByVer' = v
                    /\ l1RemovedTargetVer' = l1Version
                    /\ l1RemovedPinned' = l1Pinned
                    /\ deletedVersions' = deletedVersions \cup {v}
               ELSE UNCHANGED <<l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
                                l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                                deletedVersions>>
            /\ IF vecPresent /\ vecVersion = v
               THEN /\ vecPresent' = FALSE
                    /\ vecVersion' = 0
                    /\ vecCategory' = "none"
                    /\ vecRemovedByVer' = v
                    /\ vecRemovedTargetVer' = vecVersion
                    /\ vecRemovedWhileL1Pinned' =
                           (l1Present /\ l1Version = vecVersion /\ l1Pinned /\ l1Category # "realtime")
               ELSE UNCHANGED <<vecPresent, vecVersion, vecCategory,
                                vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>
            /\ workerCat' = [workerCat EXCEPT ![w] = "realtime"]
            /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
            /\ UNCHANGED <<versionSeq, maxVecVer, keyLockHolder, workerVer>>

\* Async Jev classifier returns action="update": executes version-guarded
\* update_exact_classification(..., expected_entry_version=ver) WHERE pinned=0.
\* If protected by l1Pinned at ver, keeps live L1 metadata and continues indexing (M2).
WorkerJevReclassifyUpdate(w, newCat) ==
    /\ workerPhase[w] = "jev_pending"
    /\ newCat \in CacheableCats
    /\ LET v == workerVer[w] IN
       /\ IF l1Present /\ l1Version = v /\ ~l1Pinned /\ l1Category # "realtime"
          THEN /\ l1Category' = newCat
               /\ l1ClassVer' = v
               /\ workerCat' = [workerCat EXCEPT ![w] = newCat]
               /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
          ELSE IF l1Present /\ l1Version = v /\ l1Pinned /\ l1Category # "realtime"
               THEN /\ UNCHANGED <<l1Category, l1ClassVer>>
                    /\ workerCat' = [workerCat EXCEPT ![w] = l1Category]
                    /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
               ELSE /\ UNCHANGED <<l1Category, l1ClassVer, workerCat>>
                    /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
       /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Pinned,
                      vecPresent, vecVersion, vecCategory, maxVecVer,
                      keyLockHolder, workerVer, deletedVersions,
                      l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                      vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

\* Heuristic-only or transient Jev classifier error: keeps initial category and embeds.
WorkerSkipClassifier(w) ==
    /\ workerPhase[w] = "jev_pending"
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   keyLockHolder, workerVer, workerCat, deletedVersions,
                   l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                   vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

\* Embedding finishes and worker acquires per-key _key_guard(cache_key) lock.
WorkerAcquireKeyLock(w) ==
    /\ workerPhase[w] = "embedding"
    /\ keyLockHolder = "none"
    /\ keyLockHolder' = w
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "locked_precheck"]
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   workerVer, workerCat, deletedVersions,
                   l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                   vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

\* Pre-upsert _live_entry check inside _key_guard: aborts and releases lock if L1
\* was deleted, superseded, or reclassified to REALTIME (reachable via L1MarkRealtimeInPlace).
WorkerPreCheck(w) ==
    /\ workerPhase[w] = "locked_precheck"
    /\ keyLockHolder = w
    /\ IF l1Present /\ l1Version = workerVer[w] /\ l1Category # "realtime"
       THEN /\ workerPhase' = [workerPhase EXCEPT ![w] = "upserting"]
            /\ UNCHANGED keyLockHolder
       ELSE /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
            /\ keyLockHolder' = "none"
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   workerVer, workerCat, deletedVersions,
                   l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                   vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

\* Vector store upsert_pointer (models unconditional Qdrant PUT while holding _key_guard).
WorkerUpsertVec(w) ==
    /\ workerPhase[w] = "upserting"
    /\ keyLockHolder = w
    /\ LET v == workerVer[w] IN
       /\ vecPresent' = TRUE
       /\ vecVersion' = v
       /\ vecCategory' = workerCat[w]
       /\ maxVecVer' = IF v > maxVecVer THEN v ELSE maxVecVer
       /\ workerPhase' = [workerPhase EXCEPT ![w] = "postcheck"]
       /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
                      keyLockHolder, workerVer, workerCat, deletedVersions,
                      l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                      vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

\* Post-upsert _live_entry check inside _key_guard: if L1 changed or became REALTIME
\* while upsert was in flight, compensate with delete_if_version(ver), then release lock.
WorkerPostCheckAndRelease(w) ==
    /\ workerPhase[w] = "postcheck"
    /\ keyLockHolder = w
    /\ LET v == workerVer[w] IN
       /\ IF l1Present /\ l1Version = v /\ l1Category # "realtime"
          THEN UNCHANGED <<vecPresent, vecVersion, vecCategory,
                           vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>
          ELSE IF vecPresent /\ vecVersion = v
               THEN /\ vecPresent' = FALSE
                    /\ vecVersion' = 0
                    /\ vecCategory' = "none"
                    /\ vecRemovedByVer' = v
                    /\ vecRemovedTargetVer' = vecVersion
                    /\ vecRemovedWhileL1Pinned' =
                           (l1Present /\ l1Version = vecVersion /\ l1Pinned /\ l1Category # "realtime")
               ELSE UNCHANGED <<vecPresent, vecVersion, vecCategory,
                                vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>
       /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
       /\ keyLockHolder' = "none"
       /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
                      maxVecVer, workerVer, workerCat, deletedVersions,
                      l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned>>

\* Terminal quiescence stutter once versionSeq reached MaxVersion, L1 cleared, and all
\* background workers terminated without holding the key lock.
Done ==
    /\ versionSeq = MaxVersion
    /\ ~l1Present
    /\ keyLockHolder = "none"
    /\ \A w \in Workers : workerPhase[w] \in {"idle", "done"}
    /\ UNCHANGED vars

Next ==
    \/ \E w \in Workers, cat \in {"semi_static", "dynamic"} : PutExactAndSpawn(w, cat)
    \/ \E w \in Workers : ScheduleReindex(w)
    \/ \E cat \in {"semi_static", "dynamic", "realtime"} : L1OverwriteWithoutWorker(cat)
    \/ AdminTogglePin
    \/ L1MarkRealtimeInPlace
    \/ L1DeleteOrEvict
    \/ \E w \in Workers : WorkerJevReclassifyDelete(w)
    \/ \E w \in Workers, cat \in CacheableCats : WorkerJevReclassifyUpdate(w, cat)
    \/ \E w \in Workers : WorkerSkipClassifier(w)
    \/ \E w \in Workers : WorkerAcquireKeyLock(w)
    \/ \E w \in Workers : WorkerPreCheck(w)
    \/ \E w \in Workers : WorkerUpsertVec(w)
    \/ \E w \in Workers : WorkerPostCheckAndRelease(w)
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants (all derived from reachable protocol transitions; non-vacuous)
\* ---------------------------------------------------------------------------

\* INV-1: Version sequence is monotonic; live L1/L2 versions stay within 1..versionSeq
\* and L2 never runs ahead of live L1.
VersionMonotonicity ==
    /\ l1Version <= versionSeq
    /\ vecVersion <= versionSeq
    /\ maxVecVer <= versionSeq
    /\ l1Present => l1Version >= 1
    /\ ~l1Present => l1Version = 0
    /\ vecPresent => vecVersion >= 1
    /\ ~vecPresent => vecVersion = 0
    /\ (l1Present /\ vecPresent) => vecVersion <= l1Version
    /\ \A w \in Workers : workerVer[w] <= versionSeq

\* INV-2: No stale Jev or compensating worker can delete a newer entry_version in L1 or L2.
NoStaleDeleteOfNewerVersion ==
    /\ (l1RemovedByVer = 0 \/ l1RemovedByVer = l1RemovedTargetVer)
    /\ (vecRemovedByVer = 0 \/ vecRemovedByVer = vecRemovedTargetVer)

\* INV-3: No stale Jev update mutates a newer L1 entry, and no stale index worker
\* overwrites a newer L2 entry_version (even on external Qdrant without update_filter).
NoStaleOverwriteOfNewerVersion ==
    /\ l1Present => l1ClassVer = l1Version
    /\ vecPresent => vecVersion >= maxVecVer

\* INV-4: REALTIME entries never leak into L2, and once workers finish post-check
\* compensation, no L1 entry marked REALTIME (including in-place reclassification)
\* retains a matching entry_version pointer in L2.
NoRealtimeLeakIntoL2 ==
    /\ vecCategory # "realtime"
    /\ vecPresent => vecCategory \in CacheableCats
    /\ ((\A w \in Workers : workerPhase[w] \in {"idle", "done"})
        /\ l1Present /\ l1Category = "realtime" /\ vecPresent)
       => vecVersion # l1Version

\* INV-5: Once all workers are quiescent, no explicitly deleted/evicted version
\* remains resurrected as an orphan pointer in L2.
NoDeletedVersionResurrectedInL2 ==
    (\A w \in Workers : workerPhase[w] \in {"idle", "done"}) /\ vecPresent =>
        vecVersion \notin deletedVersions

\* INV-6: Async Jev delete and worker compensation never delete a pinned L1 entry
\* and never delete the L2 pointer of a live pinned cacheable L1 entry (M2).
PinnedNotDeletedByJev ==
    /\ ~l1RemovedPinned
    /\ ~vecRemovedWhileL1Pinned

=============================================================================
