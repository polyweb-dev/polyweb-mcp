--------------------- MODULE CacheMultiStoreLifecycleMutant ---------------------
(*
  Mutant of CacheMultiStoreLifecycle removing the expected_entry_version CAS guard
  from WorkerJevReclassifyDelete (unconditionally deleting L1 and L2 regardless of
  entry_version). Uses the exact same TypeOK and safety invariants as the faithful
  model; TLC MUST kill this mutant on NoStaleDeleteOfNewerVersion while TypeOK
  remains satisfied.
*)

EXTENDS Naturals, FiniteSets

CONSTANTS
    Workers,
    MaxVersion

CacheableCats == {"semi_static", "dynamic", "evergreen"}
AllCats == {"none", "semi_static", "dynamic", "evergreen", "realtime"}
WorkerPhases == {
    "idle", "jev_pending", "embedding", "locked_precheck",
    "upserting", "postcheck", "done"
}

VARIABLES
    versionSeq, l1Present, l1Version, l1Category, l1ClassVer,
    vecPresent, vecVersion, vecCategory, maxVecVer,
    keyLockHolder, workerPhase, workerVer, workerCat,
    deletedVersions, l1RemovedByVer, l1RemovedTargetVer,
    vecRemovedByVer, vecRemovedTargetVer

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

\* MUTATION: drops expected_entry_version CAS guard on async Jev delete of L1 and L2!
WorkerJevReclassifyDelete(w) ==
    /\ workerPhase[w] = "jev_pending"
    /\ LET v == workerVer[w] IN
       /\ IF l1Present
          THEN /\ l1Present' = FALSE
               /\ l1Version' = 0
               /\ l1Category' = "none"
               /\ l1ClassVer' = 0
               /\ l1RemovedByVer' = v
               /\ l1RemovedTargetVer' = l1Version
               /\ deletedVersions' = deletedVersions \cup {l1Version}
          ELSE UNCHANGED <<l1Present, l1Version, l1Category, l1ClassVer,
                           l1RemovedByVer, l1RemovedTargetVer, deletedVersions>>
       /\ IF vecPresent
          THEN /\ vecPresent' = FALSE
               /\ vecVersion' = 0
               /\ vecCategory' = "none"
               /\ vecRemovedByVer' = v
               /\ vecRemovedTargetVer' = vecVersion
          ELSE UNCHANGED <<vecPresent, vecVersion, vecCategory,
                           vecRemovedByVer, vecRemovedTargetVer>>
       /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
       /\ UNCHANGED <<versionSeq, maxVecVer, keyLockHolder, workerVer, workerCat>>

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

WorkerSkipClassifier(w) ==
    /\ workerPhase[w] = "jev_pending"
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   keyLockHolder, workerVer, workerCat, deletedVersions,
                   l1RemovedByVer, l1RemovedTargetVer,
                   vecRemovedByVer, vecRemovedTargetVer>>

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

NoStaleDeleteOfNewerVersion ==
    /\ (l1RemovedByVer = 0 \/ l1RemovedByVer = l1RemovedTargetVer)
    /\ (vecRemovedByVer = 0 \/ vecRemovedByVer = vecRemovedTargetVer)

NoStaleOverwriteOfNewerVersion ==
    /\ l1Present => l1ClassVer = l1Version
    /\ vecPresent => vecVersion >= maxVecVer

NoRealtimeLeakIntoL2 ==
    /\ vecCategory # "realtime"
    /\ vecPresent => vecCategory \in CacheableCats

NoDeletedVersionResurrectedInL2 ==
    (\A w \in Workers : workerPhase[w] \in {"idle", "done"}) /\ vecPresent =>
        vecVersion \notin deletedVersions

=============================================================================
