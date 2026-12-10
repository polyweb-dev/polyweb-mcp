--------------------- MODULE CacheMultiStoreLifecycleMutant ---------------------
(*
  Mutant of CacheMultiStoreLifecycle reproducing the PR #126 pre-fix bug:
  dropping the (cache_key, created_at) existence guard & post-upsert check
  lets an in-flight index worker resurrect an orphan vector after AdminPurge.
  TLC MUST kill this mutant on NoOrphanVectorAfterPurge.
*)

EXTENDS Naturals

CONSTANTS
    Workers,
    MaxVersion

VARIABLES
    l1Present, l1Version, l1ClassVersion, l1Pinned, pinnedByAdmin,
    vecPresent, vecVersion, vecPinned,
    workerPhase, workerVer, configGen, clientClosed, useAfterClose

vars == <<l1Present, l1Version, l1ClassVersion, l1Pinned, pinnedByAdmin,
          vecPresent, vecVersion, vecPinned,
          workerPhase, workerVer, configGen, clientClosed, useAfterClose>>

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
       /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
       /\ workerVer' = [workerVer EXCEPT ![w] = nextVer]
       /\ UNCHANGED <<vecPresent, vecVersion, vecPinned, configGen, clientClosed, useAfterClose>>

\* MUTATION: unconditional upsert with no (cache_key, created_at) check or compensation.
WorkerUpsertUnguarded(w) ==
    /\ workerPhase[w] = "embedding"
    /\ vecPresent' = TRUE
    /\ vecVersion' = workerVer[w]
    /\ vecPinned' = l1Pinned
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
    /\ UNCHANGED <<l1Present, l1Version, l1ClassVersion, l1Pinned, pinnedByAdmin,
                   workerVer, configGen, clientClosed, useAfterClose>>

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

Done ==
    /\ \A w \in Workers : workerPhase[w] = "done"
    /\ UNCHANGED vars

Next ==
    \/ \E w \in Workers : WriteL1AndSpawn(w)
    \/ \E w \in Workers : WorkerUpsertUnguarded(w)
    \/ AdminPurge
    \/ Done

Spec == Init /\ [][Next]_vars

NoOrphanVectorAfterPurge ==
    (\A w \in Workers : workerPhase[w] \in {"idle", "done"}) /\ ~l1Present => ~vecPresent

=============================================================================
