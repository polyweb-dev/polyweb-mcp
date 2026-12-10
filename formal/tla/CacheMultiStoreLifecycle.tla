------------------------ MODULE CacheMultiStoreLifecycle ------------------------
(*
  Faithful TLA+ model of Polyweb's multi-store L1 (SQLite) + L2 (SQLite/Qdrant)
  cache write, async reclassification/embedding, purge, pin, and config-swap protocol.

  Covered source files:
    - src/polyweb/services/cache_semantic.py
        SemanticCacheEngine._reclassify_async (expected_created_at CAS),
        SemanticCacheEngine.index_entry (pre-upsert + post-upsert version check
        with compensating delete on external vector DBs),
        SemanticCacheEngine.delete_exact_keys (cold-start policy_loader),
        shared httpx.AsyncClient closed once in aclose() after task drain.
    - src/polyweb/persistence/cache/sqlite_store.py
        put_exact (pinned = MAX(old.pinned, new.pinned)),
        update_exact_classification (WHERE cache_key = ? AND created_at = ?),
        purge_exact.
    - src/polyweb/persistence/cache/sqlite_vec_store.py
        _upsert_vector_sync (atomic existence + created_at check copying live pinned).
*)

EXTENDS Naturals

CONSTANTS
    Workers,    \* {"w1", "w2"}
    MaxVersion  \* 2

VARIABLES
    l1Present,        \* BOOLEAN: whether key K currently exists in L1 exact_search_cache
    l1Version,        \* 0..MaxVersion: monotonic created_at version of key K
    l1ClassVersion,   \* 0..MaxVersion: version whose classification is stored on L1
    l1Pinned,         \* BOOLEAN: live pinned flag in L1
    pinnedByAdmin,    \* BOOLEAN: ghost bit set when admin pinned the live L1 entry
    vecPresent,       \* BOOLEAN: whether pointer for key K exists in external vector store
    vecVersion,       \* 0..MaxVersion: version of pointer currently stored in vector store
    vecPinned,        \* BOOLEAN: pinned flag stored with vector pointer
    workerPhase,      \* [Workers -> {"idle", "reclassifying", "embedding", "upserting", "postcheck", "done"}]
    workerVer,        \* [Workers -> 0..MaxVersion]
    configGen,        \* 1..2: live infrastructure config generation
    clientClosed,     \* BOOLEAN: shared httpx.AsyncClient closed flag
    useAfterClose     \* BOOLEAN: ghost bit set if any worker uses a closed HTTP client

vars == <<l1Present, l1Version, l1ClassVersion, l1Pinned, pinnedByAdmin,
          vecPresent, vecVersion, vecPinned,
          workerPhase, workerVer, configGen, clientClosed, useAfterClose>>

TypeOK ==
    /\ l1Present \in BOOLEAN
    /\ l1Version \in 0..MaxVersion
    /\ l1ClassVersion \in 0..MaxVersion
    /\ l1Pinned \in BOOLEAN
    /\ pinnedByAdmin \in BOOLEAN
    /\ vecPresent \in BOOLEAN
    /\ vecVersion \in 0..MaxVersion
    /\ vecPinned \in BOOLEAN
    /\ workerPhase \in [Workers -> {"idle", "reclassifying", "embedding", "upserting", "postcheck", "done"}]
    /\ workerVer \in [Workers -> 0..MaxVersion]
    /\ configGen \in 1..2
    /\ clientClosed \in BOOLEAN
    /\ useAfterClose \in BOOLEAN

Init ==
    /\ l1Present = FALSE
    /\ l1Version = 0
    /\ l1ClassVersion = 0
    /\ l1Pinned = FALSE
    /\ pinnedByAdmin = FALSE
    /\ vecPresent = FALSE
    /\ vecVersion = 0
    /\ vecPinned = FALSE
    /\ workerPhase = [w \in Workers |-> "idle"]
    /\ workerVer = [w \in Workers |-> 0]
    /\ configGen = 1
    /\ clientClosed = FALSE
    /\ useAfterClose = FALSE

\* L1 write-through spawns an idle background index worker for the new version.
\* ON CONFLICT DO UPDATE preserves pinned = MAX(old.pinned, excluded.pinned).
WriteL1AndSpawn(w) ==
    /\ ~clientClosed
    /\ workerPhase[w] = "idle"
    /\ l1Version < MaxVersion
    /\ LET nextVer == l1Version + 1 IN
       /\ l1Present' = TRUE
       /\ l1Version' = nextVer
       /\ l1ClassVersion' = nextVer
       /\ l1Pinned' = IF l1Present THEN l1Pinned ELSE FALSE
       /\ pinnedByAdmin' = IF l1Present THEN pinnedByAdmin ELSE FALSE
       /\ workerPhase' = [workerPhase EXCEPT ![w] = "reclassifying"]
       /\ workerVer' = [workerVer EXCEPT ![w] = nextVer]
       /\ UNCHANGED <<vecPresent, vecVersion, vecPinned, configGen, clientClosed, useAfterClose>>

\* Async reclassification guarded by WHERE cache_key = ? AND created_at = expected_created_at.
\* If L1 was purged or overwritten by a newer version, aborts indexing immediately.
WorkerReclassify(w) ==
    /\ workerPhase[w] = "reclassifying"
    /\ IF l1Present /\ l1Version = workerVer[w]
       THEN /\ l1ClassVersion' = workerVer[w]
            /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
       ELSE /\ UNCHANGED l1ClassVersion
            /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
    /\ UNCHANGED <<l1Present, l1Version, l1Pinned, pinnedByAdmin,
                   vecPresent, vecVersion, vecPinned, workerVer,
                   configGen, clientClosed, useAfterClose>>

\* Worker calls HTTP embedding provider over the shared AsyncClient, then runs
\* pre-upsert exact_entry_matches_version check before touching the vector store.
WorkerEmbedAndPreCheck(w) ==
    /\ workerPhase[w] = "embedding"
    /\ useAfterClose' = (useAfterClose \/ clientClosed)
    /\ IF l1Present /\ l1Version = workerVer[w]
       THEN workerPhase' = [workerPhase EXCEPT ![w] = "upserting"]
       ELSE workerPhase' = [workerPhase EXCEPT ![w] = "done"]
    /\ UNCHANGED <<l1Present, l1Version, l1ClassVersion, l1Pinned, pinnedByAdmin,
                   vecPresent, vecVersion, vecPinned, workerVer, configGen, clientClosed>>

\* Worker sends pointer upsert to external vector store (e.g. Qdrant).
WorkerUpsertVec(w) ==
    /\ workerPhase[w] = "upserting"
    /\ useAfterClose' = (useAfterClose \/ clientClosed)
    /\ vecPresent' = TRUE
    /\ vecVersion' = workerVer[w]
    /\ vecPinned' = l1Pinned
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "postcheck"]
    /\ UNCHANGED <<l1Present, l1Version, l1ClassVersion, l1Pinned, pinnedByAdmin,
                   workerVer, configGen, clientClosed>>

\* Post-upsert compensation for external vector stores: if L1 was purged or
\* superseded while the upsert network RTT was in flight, delete the pointer.
WorkerPostCheck(w) ==
    /\ workerPhase[w] = "postcheck"
    /\ useAfterClose' = (useAfterClose \/ clientClosed)
    /\ IF l1Present /\ l1Version = workerVer[w]
       THEN UNCHANGED <<vecPresent, vecVersion, vecPinned>>
       ELSE /\ vecPresent' = FALSE
            /\ vecVersion' = 0
            /\ vecPinned' = FALSE
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
    /\ UNCHANGED <<l1Present, l1Version, l1ClassVersion, l1Pinned, pinnedByAdmin,
                   workerVer, configGen, clientClosed>>

\* Admin pins the live L1 entry.
AdminPin ==
    /\ ~clientClosed
    /\ l1Present
    /\ ~l1Pinned
    /\ l1Pinned' = TRUE
    /\ pinnedByAdmin' = TRUE
    /\ UNCHANGED <<l1Present, l1Version, l1ClassVersion,
                   vecPresent, vecVersion, vecPinned,
                   workerPhase, workerVer, configGen, clientClosed, useAfterClose>>

\* Admin purge/delete removes L1 and invokes delete_exact_keys (which loads active
\* Qdrant config on demand even on cold start) to remove the vector pointer.
AdminPurge ==
    /\ ~clientClosed
    /\ l1Present
    /\ l1Present' = FALSE
    /\ l1Pinned' = FALSE
    /\ pinnedByAdmin' = FALSE
    /\ vecPresent' = FALSE
    /\ vecVersion' = 0
    /\ vecPinned' = FALSE
    /\ UNCHANGED <<l1Version, l1ClassVersion, workerPhase, workerVer,
                   configGen, clientClosed, useAfterClose>>

\* Live infrastructure config swap advances configGen without closing the shared HTTP client.
AdminConfigSwap ==
    /\ ~clientClosed
    /\ configGen < 2
    /\ configGen' = configGen + 1
    /\ UNCHANGED <<l1Present, l1Version, l1ClassVersion, l1Pinned, pinnedByAdmin,
                   vecPresent, vecVersion, vecPinned,
                   workerPhase, workerVer, clientClosed, useAfterClose>>

\* CacheService.aclose() drains all background tasks BEFORE calling semantic.aclose().
ShutdownAfterDrain ==
    /\ ~clientClosed
    /\ \A w \in Workers : workerPhase[w] \in {"idle", "done"}
    /\ clientClosed' = TRUE
    /\ UNCHANGED <<l1Present, l1Version, l1ClassVersion, l1Pinned, pinnedByAdmin,
                   vecPresent, vecVersion, vecPinned,
                   workerPhase, workerVer, configGen, useAfterClose>>

Done ==
    /\ clientClosed
    /\ UNCHANGED vars

Next ==
    \/ \E w \in Workers : WriteL1AndSpawn(w)
    \/ \E w \in Workers : WorkerReclassify(w)
    \/ \E w \in Workers : WorkerEmbedAndPreCheck(w)
    \/ \E w \in Workers : WorkerUpsertVec(w)
    \/ \E w \in Workers : WorkerPostCheck(w)
    \/ AdminPin
    \/ AdminPurge
    \/ AdminConfigSwap
    \/ ShutdownAfterDrain
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants
\* ---------------------------------------------------------------------------

\* INV-1: Once all index workers are quiescent, a purged L1 key has zero orphan vector.
NoOrphanVectorAfterPurge ==
    (\A w \in Workers : workerPhase[w] \in {"idle", "done"}) /\ ~l1Present => ~vecPresent

\* INV-2: Once quiescent, a stored vector never has a newer/stale version mismatch vs L1,
\* and an older worker never regresses L1's classification version.
NoStaleVersionOverwrite ==
    /\ (l1Present /\ vecPresent) => l1Version >= vecVersion
    /\ l1Present => l1ClassVersion = l1Version

\* INV-3: Admin pin on a live entry is preserved across overwrites & async indexing.
PinnedPreservedAcrossIndexAndOverwrite ==
    (pinnedByAdmin /\ l1Present) => l1Pinned

\* INV-4: Live config swap never triggers use-after-close on an in-flight HTTP client.
NoUseAfterCloseOnConfigSwap ==
    ~useAfterClose

=============================================================================
