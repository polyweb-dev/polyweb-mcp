------------------------ MODULE CacheMultiStoreLifecycle ------------------------
(*
  Faithful TLA+ model of Polyweb's multi-store L1 (SQLite exact_search_cache) +
  L2 (SQLite semantic_vectors or external Qdrant) write, async Jev
  reclassification, async vector indexing, concurrent overwrite, and
  delete/eviction lifecycle with monotonic entry_version CAS (TLA-06).

  Covered source files:
    - src/polyweb/persistence/cache/sqlite_store.py
        SQLiteCacheStore.put_exact (monotonic cache_meta.entry_version_seq),
        update_exact_classification (WHERE cache_key=? AND pinned=0 AND entry_version=?),
        delete_exact_by_key (WHERE cache_key=? AND entry_version=?).
    - src/polyweb/persistence/cache/sqlite_vec_store.py
        SQLiteVectorCacheStore.upsert_pointer (WHERE excluded.entry_version >= entry_version),
        delete_if_version (WHERE entry_id=? AND entry_version=?).
    - src/polyweb/persistence/cache/qdrant_store.py
        QdrantVectorCacheStore.upsert_pointer (unconditional PUT),
        delete_if_version (has_id + entry_version filter), delete_by_keys.
    - src/polyweb/services/cache_semantic.py
        SemanticCacheEngine.schedule_index (skips REALTIME),
        _reclassify_entry (plan_reclassification_update + versioned delete/update),
        _upsert_guarded (_key_guard per-key lock + precheck + upsert + postcheck
        delete_if_version compensation), schedule_invalidate.
*)

EXTENDS Naturals, FiniteSets

CONSTANTS
    Workers,    \* {"w1", "w2"}
    MaxVersion  \* 3

CacheableCats == {"semi_static", "dynamic", "evergreen"}
AllCats == {"none", "semi_static", "dynamic", "evergreen", "realtime"}
WorkerPhases == {
    "idle", "jev_pending", "embedding", "locked_precheck",
    "upserting", "postcheck", "done"
}

VARIABLES
    versionSeq,          \* 0..MaxVersion: monotonic cache_meta.entry_version_seq
    l1Present,           \* BOOLEAN: key K currently present in L1 exact_search_cache
    l1Version,           \* 0..MaxVersion: exact_search_cache.entry_version (0 when absent)
    l1Category,          \* AllCats: category stored in L1 ("none" when absent)
    l1ClassVer,          \* 0..MaxVersion: worker version that last wrote L1 category/TTL
    vecPresent,          \* BOOLEAN: pointer for key K currently present in L2 vector store
    vecVersion,          \* 0..MaxVersion: entry_version of pointer in L2 (0 when absent)
    vecCategory,         \* AllCats: category of pointer in L2 ("none" when absent)
    maxVecVer,           \* 0..MaxVersion: highest entry_version ever written to L2 for key K
    keyLockHolder,       \* Workers \cup {"none"}: SemanticCacheEngine._key_guard(K)
    workerPhase,         \* [Workers -> WorkerPhases]
    workerVer,           \* [Workers -> 0..MaxVersion]: entry_version captured at schedule_index
    workerCat,           \* [Workers -> CacheableCats]: category carried by background worker
    deletedVersions,     \* SUBSET (1..MaxVersion): versions explicitly deleted/evicted
    l1RemovedByVer,      \* 0..MaxVersion: workerVer of last worker L1 delete (0 = none/admin)
    l1RemovedTargetVer,  \* 0..MaxVersion: l1Version actually deleted by last worker L1 delete
    vecRemovedByVer,     \* 0..MaxVersion: workerVer of last worker L2 delete (0 = none/admin)
    vecRemovedTargetVer  \* 0..MaxVersion: vecVersion actually deleted by last worker L2 delete

vars == <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer,
          vecPresent, vecVersion, vecCategory, maxVecVer,
          keyLockHolder, workerPhase, workerVer, workerCat,
          deletedVersions, l1RemovedByVer, l1RemovedTargetVer,
          vecRemovedByVer, vecRemovedTargetVer>>

TypeOK ==
    /\ versionSeq \in 0..MaxVersion
    /\ l1Present \in BOOLEAN
    /\ l1Version \in 0..MaxVersion
    /\ l1Category \in AllCats
    /\ l1ClassVer \in 0..MaxVersion
    /\ vecPresent \in BOOLEAN
    /\ vecVersion \in 0..MaxVersion
    /\ vecCategory \in AllCats
    /\ maxVecVer \in 0..MaxVersion
    /\ keyLockHolder \in Workers \cup {"none"}
    /\ workerPhase \in [Workers -> WorkerPhases]
    /\ workerVer \in [Workers -> 0..MaxVersion]
    /\ workerCat \in [Workers -> CacheableCats]
    /\ deletedVersions \subseteq (1..MaxVersion)
    /\ l1RemovedByVer \in 0..MaxVersion
    /\ l1RemovedTargetVer \in 0..MaxVersion
    /\ vecRemovedByVer \in 0..MaxVersion
    /\ vecRemovedTargetVer \in 0..MaxVersion

Init ==
    /\ versionSeq = 0
    /\ l1Present = FALSE
    /\ l1Version = 0
    /\ l1Category = "none"
    /\ l1ClassVer = 0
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
    /\ vecRemovedByVer = 0
    /\ vecRemovedTargetVer = 0

\* CacheService._write_search writes a cacheable L1 entry (bumping entry_version_seq)
\* and schedules an idle background index/reclassify worker via schedule_index.
\* Leaves external L2 untouched until async indexing runs (strictly models Qdrant too).
PutExactAndSpawn(w, cat) ==
    /\ workerPhase[w] = "idle"
    /\ versionSeq < MaxVersion
    /\ cat \in {"semi_static", "dynamic"}
    /\ LET nextVer == versionSeq + 1 IN
       /\ versionSeq' = nextVer
       /\ l1Present' = TRUE
       /\ l1Version' = nextVer
       /\ l1Category' = cat
       /\ l1ClassVer' = nextVer
       /\ workerPhase' = [workerPhase EXCEPT ![w] = "jev_pending"]
       /\ workerVer' = [workerVer EXCEPT ![w] = nextVer]
       /\ workerCat' = [workerCat EXCEPT ![w] = cat]
       /\ UNCHANGED <<vecPresent, vecVersion, vecCategory, maxVecVer,
                      keyLockHolder, deletedVersions,
                      l1RemovedByVer, l1RemovedTargetVer,
                      vecRemovedByVer, vecRemovedTargetVer>>

\* Concurrent L1 overwrite (e.g. when background queue is full or a REALTIME entry is
\* written, which schedule_index skips). Bumps entry_version_seq monotonically.
L1OverwriteWithoutWorker(cat) ==
    /\ versionSeq < MaxVersion
    /\ cat \in {"semi_static", "dynamic", "realtime"}
    /\ LET nextVer == versionSeq + 1 IN
       /\ versionSeq' = nextVer
       /\ l1Present' = TRUE
       /\ l1Version' = nextVer
       /\ l1Category' = cat
       /\ l1ClassVer' = nextVer
       /\ UNCHANGED <<vecPresent, vecVersion, vecCategory, maxVecVer,
                      keyLockHolder, workerPhase, workerVer, workerCat,
                      deletedVersions, l1RemovedByVer, l1RemovedTargetVer,
                      vecRemovedByVer, vecRemovedTargetVer>>

\* Admin delete or TTL/LRU eviction removes L1 and invalidates L2 via delete_by_keys.
L1DeleteOrEvict ==
    /\ l1Present
    /\ deletedVersions' = deletedVersions \cup {l1Version}
    /\ l1Present' = FALSE
    /\ l1Version' = 0
    /\ l1Category' = "none"
    /\ l1ClassVer' = 0
    /\ vecPresent' = FALSE
    /\ vecVersion' = 0
    /\ vecCategory' = "none"
    /\ l1RemovedByVer' = 0
    /\ l1RemovedTargetVer' = 0
    /\ vecRemovedByVer' = 0
    /\ vecRemovedTargetVer' = 0
    /\ UNCHANGED <<versionSeq, maxVecVer, keyLockHolder,
                   workerPhase, workerVer, workerCat>>

\* Async Jev classifier returns action="delete" (REALTIME / PII / not_cacheable):
\* executes version-guarded L1 delete_exact_by_key(..., expected_entry_version=ver)
\* and version-guarded L2 delete_if_version(entry_id, expected_entry_version=ver).
WorkerJevReclassifyDelete(w) ==
    /\ workerPhase[w] = "jev_pending"
    /\ LET v == workerVer[w] IN
       /\ IF l1Present /\ l1Version = v
          THEN /\ l1Present' = FALSE
               /\ l1Version' = 0
               /\ l1Category' = "none"
               /\ l1ClassVer' = 0
               /\ l1RemovedByVer' = v
               /\ l1RemovedTargetVer' = l1Version
               /\ deletedVersions' = deletedVersions \cup {v}
          ELSE UNCHANGED <<l1Present, l1Version, l1Category, l1ClassVer,
                           l1RemovedByVer, l1RemovedTargetVer, deletedVersions>>
       /\ IF vecPresent /\ vecVersion = v
          THEN /\ vecPresent' = FALSE
               /\ vecVersion' = 0
               /\ vecCategory' = "none"
               /\ vecRemovedByVer' = v
               /\ vecRemovedTargetVer' = vecVersion
          ELSE UNCHANGED <<vecPresent, vecVersion, vecCategory,
                           vecRemovedByVer, vecRemovedTargetVer>>
       /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
       /\ UNCHANGED <<versionSeq, maxVecVer, keyLockHolder, workerVer, workerCat>>

\* Async Jev classifier returns action="update": executes version-guarded
\* update_exact_classification(..., expected_entry_version=ver). Aborts if stale.
WorkerJevReclassifyUpdate(w, newCat) ==
    /\ workerPhase[w] = "jev_pending"
    /\ newCat \in CacheableCats
    /\ LET v == workerVer[w] IN
       /\ IF l1Present /\ l1Version = v
          THEN /\ l1Category' = newCat
               /\ l1ClassVer' = v
               /\ workerCat' = [workerCat EXCEPT ![w] = newCat]
               /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
          ELSE /\ UNCHANGED <<l1Category, l1ClassVer, workerCat>>
               /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
       /\ UNCHANGED <<versionSeq, l1Present, l1Version,
                      vecPresent, vecVersion, vecCategory, maxVecVer,
                      keyLockHolder, workerVer, deletedVersions,
                      l1RemovedByVer, l1RemovedTargetVer,
                      vecRemovedByVer, vecRemovedTargetVer>>

\* Heuristic-only or transient Jev classifier error: keeps initial category and embeds.
WorkerSkipClassifier(w) ==
    /\ workerPhase[w] = "jev_pending"
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   keyLockHolder, workerVer, workerCat, deletedVersions,
                   l1RemovedByVer, l1RemovedTargetVer,
                   vecRemovedByVer, vecRemovedTargetVer>>

\* Embedding finishes and worker acquires per-key _key_guard(cache_key) lock.
WorkerAcquireKeyLock(w) ==
    /\ workerPhase[w] = "embedding"
    /\ keyLockHolder = "none"
    /\ keyLockHolder' = w
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "locked_precheck"]
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   workerVer, workerCat, deletedVersions,
                   l1RemovedByVer, l1RemovedTargetVer,
                   vecRemovedByVer, vecRemovedTargetVer>>

\* Pre-upsert _live_entry check inside _key_guard: aborts and releases lock if L1
\* was deleted, superseded, or became REALTIME.
WorkerPreCheck(w) ==
    /\ workerPhase[w] = "locked_precheck"
    /\ keyLockHolder = w
    /\ IF l1Present /\ l1Version = workerVer[w] /\ l1Category # "realtime"
       THEN /\ workerPhase' = [workerPhase EXCEPT ![w] = "upserting"]
            /\ UNCHANGED keyLockHolder
       ELSE /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
            /\ keyLockHolder' = "none"
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   workerVer, workerCat, deletedVersions,
                   l1RemovedByVer, l1RemovedTargetVer,
                   vecRemovedByVer, vecRemovedTargetVer>>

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
       /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer,
                      keyLockHolder, workerVer, workerCat, deletedVersions,
                      l1RemovedByVer, l1RemovedTargetVer,
                      vecRemovedByVer, vecRemovedTargetVer>>

\* Post-upsert _live_entry check inside _key_guard: if L1 changed while upsert was
\* in flight, compensate with delete_if_version(entry_id, expected_entry_version=ver),
\* then release _key_guard.
WorkerPostCheckAndRelease(w) ==
    /\ workerPhase[w] = "postcheck"
    /\ keyLockHolder = w
    /\ LET v == workerVer[w] IN
       /\ IF l1Present /\ l1Version = v /\ l1Category # "realtime"
          THEN UNCHANGED <<vecPresent, vecVersion, vecCategory,
                           vecRemovedByVer, vecRemovedTargetVer>>
          ELSE IF vecPresent /\ vecVersion = v
               THEN /\ vecPresent' = FALSE
                    /\ vecVersion' = 0
                    /\ vecCategory' = "none"
                    /\ vecRemovedByVer' = v
                    /\ vecRemovedTargetVer' = vecVersion
               ELSE UNCHANGED <<vecPresent, vecVersion, vecCategory,
                                vecRemovedByVer, vecRemovedTargetVer>>
       /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
       /\ keyLockHolder' = "none"
       /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer,
                      maxVecVer, workerVer, workerCat, deletedVersions,
                      l1RemovedByVer, l1RemovedTargetVer>>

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
    \/ \E cat \in {"semi_static", "dynamic", "realtime"} : L1OverwriteWithoutWorker(cat)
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
\* Invariants (all derived directly from mutable protocol state; zero tautologies)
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

\* INV-4: REALTIME entries never leak into the L2 vector store.
NoRealtimeLeakIntoL2 ==
    /\ vecCategory # "realtime"
    /\ vecPresent => vecCategory \in CacheableCats

\* INV-5: Once all workers are quiescent, no explicitly deleted/evicted version
\* remains resurrected as an orphan pointer in L2.
NoDeletedVersionResurrectedInL2 ==
    (\A w \in Workers : workerPhase[w] \in {"idle", "done"}) /\ vecPresent =>
        vecVersion \notin deletedVersions

=============================================================================
