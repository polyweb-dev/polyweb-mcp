--------------------- MODULE CacheMultiStoreLifecycleMutant ---------------------
(*
  Mutant of CacheMultiStoreLifecycle removing the expected_entry_version CAS guard
  from WorkerJevReclassifyDelete (unconditionally deleting unpinned L1 and L2
  regardless of entry_version). Uses the exact same TypeOK and safety invariants
  as the faithful model; TLC MUST kill this mutant on NoStaleDeleteOfNewerVersion
  while TypeOK remains satisfied.
*)

EXTENDS Naturals, FiniteSets

CONSTANTS
    Workers,
    MaxVersion

CacheableCats == {"semi_static", "dynamic", "evergreen"}
WorkerCats == {"semi_static", "dynamic", "evergreen", "realtime"}
AllCats == {"none", "semi_static", "dynamic", "evergreen", "realtime"}
WorkerPhases == {
    "idle", "jev_pending", "embedding", "locked_precheck",
    "upserting", "postcheck", "done"
}

VARIABLES
    versionSeq, l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
    vecPresent, vecVersion, vecCategory, maxVecVer,
    keyLockHolder, workerPhase, workerVer, workerCat,
    deletedVersions, l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
    vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned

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

AdminTogglePin ==
    /\ l1Present
    /\ l1Pinned' = ~l1Pinned
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   keyLockHolder, workerPhase, workerVer, workerCat,
                   deletedVersions, l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                   vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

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

\* MUTATION: drops expected_entry_version CAS guard on async Jev delete of L1 and L2!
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
       ELSE /\ IF l1Present /\ ~l1Pinned
               THEN /\ l1Present' = FALSE
                    /\ l1Version' = 0
                    /\ l1Category' = "none"
                    /\ l1ClassVer' = 0
                    /\ l1Pinned' = FALSE
                    /\ l1RemovedByVer' = v
                    /\ l1RemovedTargetVer' = l1Version
                    /\ l1RemovedPinned' = l1Pinned
                    /\ deletedVersions' = deletedVersions \cup {l1Version}
               ELSE UNCHANGED <<l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
                                l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                                deletedVersions>>
            /\ IF vecPresent /\ ~(l1Present /\ l1Version = vecVersion /\ l1Pinned /\ l1Category # "realtime")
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

WorkerSkipClassifier(w) ==
    /\ workerPhase[w] = "jev_pending"
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
    /\ UNCHANGED <<versionSeq, l1Present, l1Version, l1Category, l1ClassVer, l1Pinned,
                   vecPresent, vecVersion, vecCategory, maxVecVer,
                   keyLockHolder, workerVer, workerCat, deletedVersions,
                   l1RemovedByVer, l1RemovedTargetVer, l1RemovedPinned,
                   vecRemovedByVer, vecRemovedTargetVer, vecRemovedWhileL1Pinned>>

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
    /\ ((\A w \in Workers : workerPhase[w] \in {"idle", "done"})
        /\ l1Present /\ l1Category = "realtime" /\ vecPresent)
       => vecVersion # l1Version

NoDeletedVersionResurrectedInL2 ==
    (\A w \in Workers : workerPhase[w] \in {"idle", "done"}) /\ vecPresent =>
        vecVersion \notin deletedVersions

PinnedNotDeletedByJev ==
    /\ ~l1RemovedPinned
    /\ ~vecRemovedWhileL1Pinned

=============================================================================
