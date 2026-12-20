--------------------------- MODULE VaultCASMutant ---------------------------
(*
  Mutant of VaultCAS reproducing the cross-namespace dual-revision CAS gap:
  on a cross-namespace write ({"storage", "cache"} or {"models", "cache"}),
  the writer verifies ONLY the primary namespace's expected revision and
  silently overwrites "cache" even when another admin concurrently edited
  "cache". Uses the exact same safety invariants as VaultCAS; TLC MUST kill
  this mutant on NoSilentCrossNamespaceOverwrite while TypeOK stays satisfied.
*)

EXTENDS Naturals, FiniteSets, TLC

CONSTANTS
    AdminActors,
    ReadOnly,
    MaxRev

Actors == AdminActors \cup {ReadOnly}
AdminPerms == Permutations(AdminActors)
Namespaces == {"cache", "storage", "models"}
TargetSets == {
    {"cache"},
    {"storage"},
    {"models"},
    {"storage", "cache"},
    {"models", "cache"}
}
Urls == {"u1", "u2"}
Modes == {"rotate", "clear", "change_url_no_key", "noop_meta"}

KeyOf(ns, u) ==
    IF ns = "cache" THEN (IF u = "u1" THEN "k_c1" ELSE "k_c2")
    ELSE IF ns = "storage" THEN (IF u = "u1" THEN "k_s1" ELSE "k_s2")
    ELSE (IF u = "u1" THEN "k_m1" ELSE "k_m2")

AllKeys == {"k_c1", "k_c2", "k_s1", "k_s2", "k_m1", "k_m2"}
SlotValues == AllKeys \cup {"none", "tombstone"}
ResolvedKey(slotVal) == IF slotVal \in {"none", "tombstone"} THEN "none" ELSE slotVal

PrimaryNs(targets) ==
    IF "storage" \in targets THEN "storage"
    ELSE IF "models" \in targets THEN "models"
    ELSE "cache"

InitNsRev == [ns \in Namespaces |-> 0]
InitVaultSlots == [
    ns \in Namespaces |-> [r \in 0..MaxRev |-> IF r = 0 THEN KeyOf(ns, "u1") ELSE "none"]
]
MaxVaultOps == 2 * Cardinality(Actors)

VARIABLES
    nsRev,
    nsUrl,
    nsVaultRev,
    activeSecretExpected,
    vaultSlots,
    vaultMutationCount,
    committedVaultOps,
    staleCrossNsCommits,
    actorPhase,
    actorTargets,
    actorReadRev,
    actorTargetUrl,
    actorMode,
    actorPreEncRev,
    readerPhase,
    readerNs,
    readerUrl,
    readerVaultRev

vars == <<nsRev, nsUrl, nsVaultRev, activeSecretExpected,
          vaultSlots, vaultMutationCount, committedVaultOps, staleCrossNsCommits,
          actorPhase, actorTargets, actorReadRev, actorTargetUrl, actorMode, actorPreEncRev,
          readerPhase, readerNs, readerUrl, readerVaultRev>>

ClearActorScratch(a) ==
    /\ actorTargets' = [actorTargets EXCEPT ![a] = {"cache"}]
    /\ actorReadRev' = [actorReadRev EXCEPT ![a] = InitNsRev]
    /\ actorTargetUrl' = [actorTargetUrl EXCEPT ![a] = "u1"]
    /\ actorMode' = [actorMode EXCEPT ![a] = "rotate"]
    /\ actorPreEncRev' = [actorPreEncRev EXCEPT ![a] = InitNsRev]

TypeOK ==
    /\ nsRev \in [Namespaces -> 0..MaxRev]
    /\ nsUrl \in [Namespaces -> Urls]
    /\ nsVaultRev \in [Namespaces -> 0..MaxRev]
    /\ activeSecretExpected \in [Namespaces -> BOOLEAN]
    /\ vaultSlots \in [Namespaces -> [0..MaxRev -> SlotValues]]
    /\ vaultMutationCount \in 0..MaxVaultOps
    /\ committedVaultOps \in 0..MaxVaultOps
    /\ staleCrossNsCommits \in 0..Cardinality(Actors)
    /\ actorPhase \in [Actors -> {"idle", "prepared", "done", "denied", "conflict", "aborted"}]
    /\ actorTargets \in [Actors -> TargetSets]
    /\ actorReadRev \in [Actors -> [Namespaces -> 0..MaxRev]]
    /\ actorTargetUrl \in [Actors -> Urls]
    /\ actorMode \in [Actors -> Modes]
    /\ actorPreEncRev \in [Actors -> [Namespaces -> 0..MaxRev]]
    /\ readerPhase \in {"idle", "loaded"}
    /\ readerNs \in Namespaces
    /\ readerUrl \in Urls
    /\ readerVaultRev \in 0..MaxRev

Init ==
    /\ nsRev = InitNsRev
    /\ nsUrl = [ns \in Namespaces |-> "u1"]
    /\ nsVaultRev = InitNsRev
    /\ activeSecretExpected = [ns \in Namespaces |-> TRUE]
    /\ vaultSlots = InitVaultSlots
    /\ vaultMutationCount = 0
    /\ committedVaultOps = 0
    /\ staleCrossNsCommits = 0
    /\ actorPhase = [a \in Actors |-> "idle"]
    /\ actorTargets = [a \in Actors |-> {"cache"}]
    /\ actorReadRev = [a \in Actors |-> InitNsRev]
    /\ actorTargetUrl = [a \in Actors |-> "u1"]
    /\ actorMode = [a \in Actors |-> "rotate"]
    /\ actorPreEncRev = [a \in Actors |-> InitNsRev]
    /\ readerPhase = "idle"
    /\ readerNs = "cache"
    /\ readerUrl = "u1"
    /\ readerVaultRev = 0

ActorReadAndPrepare(a, targets, targetUrl, mode) ==
    /\ actorPhase[a] = "idle"
    /\ targets \in TargetSets
    /\ targetUrl \in Urls
    /\ mode \in Modes
    /\ (a = ReadOnly => mode = "rotate" /\ targetUrl = "u2")
    /\ (mode = "noop_meta" => \A ns \in targets : targetUrl = nsUrl[ns])
    /\ (mode = "change_url_no_key" => \E ns \in targets : targetUrl # nsUrl[ns])
    /\ actorTargets' = [actorTargets EXCEPT ![a] = targets]
    /\ actorReadRev' = [actorReadRev EXCEPT ![a] = nsRev]
    /\ actorTargetUrl' = [actorTargetUrl EXCEPT ![a] = targetUrl]
    /\ actorMode' = [actorMode EXCEPT ![a] = mode]
    /\ actorPreEncRev' = [actorPreEncRev EXCEPT ![a] =
           [ns \in Namespaces |->
               IF ns \in targets /\ mode = "rotate" /\ nsVaultRev[ns] < MaxRev
               THEN nsVaultRev[ns] + 1
               ELSE nsVaultRev[ns]]]
    /\ actorPhase' = [actorPhase EXCEPT ![a] = "prepared"]
    /\ UNCHANGED <<nsRev, nsUrl, nsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps, staleCrossNsCommits,
                   readerPhase, readerNs, readerUrl, readerVaultRev>>

\* MUTATION: checks expected_revision ONLY on PrimaryNs(targets), ignoring stale "cache"!
ActorCommitAtomic(a) ==
    /\ actorPhase[a] = "prepared"
    /\ LET targets == actorTargets[a]
           primary == PrimaryNs(targets)
           u == actorTargetUrl[a]
           m == actorMode[a]
           primaryFresh == actorReadRev[a][primary] = nsRev[primary]
           canStep == \A ns \in targets : nsRev[ns] < MaxRev
           staleSibling == \E ns \in targets : actorReadRev[a][ns] # nsRev[ns]
           ops == IF m = "noop_meta" THEN 0 ELSE Cardinality(targets) IN
       IF a = ReadOnly
       THEN /\ actorPhase' = [actorPhase EXCEPT ![a] = "denied"]
            /\ ClearActorScratch(a)
            /\ UNCHANGED <<nsRev, nsUrl, nsVaultRev, activeSecretExpected,
                           vaultSlots, vaultMutationCount, committedVaultOps, staleCrossNsCommits,
                           readerPhase, readerNs, readerUrl, readerVaultRev>>
       ELSE IF ~(primaryFresh /\ canStep)
            THEN /\ actorPhase' = [actorPhase EXCEPT ![a] = "conflict"]
                 /\ ClearActorScratch(a)
                 /\ UNCHANGED <<nsRev, nsUrl, nsVaultRev, activeSecretExpected,
                                vaultSlots, vaultMutationCount, committedVaultOps,
                                staleCrossNsCommits, readerPhase, readerNs, readerUrl,
                                readerVaultRev>>
            ELSE /\ nsRev' = [ns \in Namespaces |->
                        IF ns \in targets THEN nsRev[ns] + 1 ELSE nsRev[ns]]
                 /\ IF m = "rotate"
                    THEN /\ nsVaultRev' = [ns \in Namespaces |->
                                IF ns \in targets THEN nsVaultRev[ns] + 1 ELSE nsVaultRev[ns]]
                         /\ nsUrl' = [ns \in Namespaces |->
                                IF ns \in targets THEN u ELSE nsUrl[ns]]
                         /\ activeSecretExpected' = [ns \in Namespaces |->
                                IF ns \in targets THEN TRUE ELSE activeSecretExpected[ns]]
                         /\ vaultSlots' = [ns \in Namespaces |->
                                IF ns \in targets
                                THEN [vaultSlots[ns] EXCEPT ![nsVaultRev[ns] + 1] = KeyOf(ns, u)]
                                ELSE vaultSlots[ns]]
                    ELSE IF m \in {"clear", "change_url_no_key"}
                         THEN /\ nsVaultRev' = [ns \in Namespaces |->
                                     IF ns \in targets THEN nsVaultRev[ns] + 1 ELSE nsVaultRev[ns]]
                              /\ nsUrl' = [ns \in Namespaces |->
                                     IF ns \in targets THEN u ELSE nsUrl[ns]]
                              /\ activeSecretExpected' = [ns \in Namespaces |->
                                     IF ns \in targets THEN FALSE ELSE activeSecretExpected[ns]]
                              /\ vaultSlots' = [ns \in Namespaces |->
                                     IF ns \in targets
                                     THEN [vaultSlots[ns] EXCEPT
                                              ![nsVaultRev[ns]] = "tombstone",
                                              ![nsVaultRev[ns] + 1] = "tombstone"]
                                     ELSE vaultSlots[ns]]
                         ELSE UNCHANGED <<nsUrl, nsVaultRev, activeSecretExpected, vaultSlots>>
                 /\ vaultMutationCount' = vaultMutationCount + ops
                 /\ committedVaultOps' = committedVaultOps + ops
                 /\ staleCrossNsCommits' = staleCrossNsCommits + IF staleSibling THEN 1 ELSE 0
                 /\ actorPhase' = [actorPhase EXCEPT ![a] = "done"]
                 /\ ClearActorScratch(a)
                 /\ UNCHANGED <<readerPhase, readerNs, readerUrl, readerVaultRev>>

Done ==
    /\ \A a \in Actors : actorPhase[a] \in {"done", "denied", "conflict", "aborted"}
    /\ readerPhase = "idle"
    /\ UNCHANGED vars

Next ==
    \/ \E a \in Actors, t \in TargetSets, u \in Urls, m \in Modes :
           ActorReadAndPrepare(a, t, u, m)
    \/ \E a \in Actors : ActorCommitAtomic(a)
    \/ Done

Spec == Init /\ [][Next]_vars

NoVaultDesyncOnCASConflict ==
    \A ns \in Namespaces :
        /\ nsVaultRev[ns] <= nsRev[ns]
        /\ IF activeSecretExpected[ns]
           THEN vaultSlots[ns][nsVaultRev[ns]] = KeyOf(ns, nsUrl[ns])
           ELSE ResolvedKey(vaultSlots[ns][nsVaultRev[ns]]) = "none"
        /\ \A r \in (nsVaultRev[ns] + 1)..MaxRev : vaultSlots[ns][r] = "none"

NoUnauthorizedVaultMutation ==
    /\ actorPhase[ReadOnly] # "done"
    /\ vaultMutationCount = committedVaultOps
    /\ (\A a \in AdminActors : actorPhase[a] # "done") =>
          /\ nsRev = InitNsRev
          /\ nsVaultRev = InitNsRev
          /\ vaultSlots = InitVaultSlots

NoCrossEndpointSecretMismatch ==
    /\ (readerPhase = "loaded" =>
          ResolvedKey(vaultSlots[readerNs][readerVaultRev]) \in
              {KeyOf(readerNs, readerUrl), "none"})
    /\ \A ns \in Namespaces, u \in Urls :
          (IF u = nsUrl[ns] THEN ResolvedKey(vaultSlots[ns][nsVaultRev[ns]]) ELSE "none")
              \in {KeyOf(ns, u), "none"}

NoSilentCrossNamespaceOverwrite ==
    staleCrossNsCommits = 0

=============================================================================
