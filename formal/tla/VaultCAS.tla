------------------------------ MODULE VaultCAS ------------------------------
(*
  Generalized TLA+ model of Polyweb's multi-namespace transactional settings +
  encrypted vault secret-slot CAS protocol with pre-encryption before
  BEGIN IMMEDIATE.

  Models single- and cross-namespace atomic writes across:
    - "cache"   (cache.<slot>.r<vault_revision>)
    - "storage" (storage.<slot>.r<vault_revision>, cross-syncing "cache")
    - "models"  (models.<slot>.r<vault_revision>, cross-syncing "cache")

  Covered source files:
    - src/polyweb/infrastructure/encrypted_store.py
        EncryptedDbSecretStore.encrypt_slot, write_preencrypted_slot_in_session,
        has_active_secret_slot_row
    - src/polyweb/services/secret_slots.py
        SecretSlotService (prepare_plan pre-encryption outside BEGIN IMMEDIATE,
        resolve_plan_in_session, apply_plan_in_session, resolve_same_origin_secret)
    - src/polyweb/services/settings.py
        SettingsService (run_system_transaction, apply_system_settings_in_session,
        verify_namespace_revisions_in_session, cas_namespace_in_session; enforces
        that vault_revision increments only with a before_commit vault hook and
        unbumped writes cannot repoint an endpoint with an active secret)
    - src/polyweb/services/cache_admin.py
        update_system_cache_config, resolve_probe_secret
*)

EXTENDS Naturals, FiniteSets, TLC

CONSTANTS
    AdminActors, \* {a1, a2}
    ReadOnly,    \* ro
    MaxRev       \* 2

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

InitNsRev == [ns \in Namespaces |-> 0]
InitVaultSlots == [
    ns \in Namespaces |-> [r \in 0..MaxRev |-> IF r = 0 THEN KeyOf(ns, "u1") ELSE "none"]
]
MaxVaultOps == 2 * Cardinality(AdminActors)

VARIABLES
    nsRev,                \* [Namespaces -> 0..MaxRev]: per-namespace settings revision
    nsUrl,                \* [Namespaces -> Urls]: active endpoint URL per namespace
    nsVaultRev,           \* [Namespaces -> 0..MaxRev]: server-owned vault_revision per namespace
    activeSecretExpected, \* [Namespaces -> BOOLEAN]: active slot expects KeyOf(ns, nsUrl[ns])
    vaultSlots,           \* [Namespaces -> [0..MaxRev -> SlotValues]]
    vaultMutationCount,   \* 0..MaxVaultOps: vault slot mutations executed
    committedVaultOps,    \* 0..MaxVaultOps: authorized committed vault slot transitions
    staleCrossNsCommits,  \* 0..Cardinality(AdminActors): cross-ns writes overwriting stale sibling
    actorPhase,           \* [Actors -> {"idle", "prepared", "done", "denied", "conflict", "aborted"}]
    actorTargets,         \* [AdminActors -> TargetSets]: namespaces targeted by this write
    actorReadRev,         \* [AdminActors -> [Namespaces -> 0..MaxRev]]: snapshot revisions
    actorTargetUrl,       \* [AdminActors -> Urls]: requested endpoint URL
    actorMode,            \* [AdminActors -> Modes]: rotate / clear / change_url_no_key / noop_meta
    readerPhase,          \* {"idle", "loaded", "done"}: split two-step runtime reader
    readerNs,             \* Namespaces: namespace snapshotted by ReaderReadSnapshot
    readerUrl,            \* Urls: endpoint URL snapshotted by ReaderReadSnapshot
    readerVaultRev        \* 0..MaxRev: vault_revision snapshotted by ReaderReadSnapshot

vars == <<nsRev, nsUrl, nsVaultRev, activeSecretExpected,
          vaultSlots, vaultMutationCount, committedVaultOps, staleCrossNsCommits,
          actorPhase, actorTargets, actorReadRev, actorTargetUrl, actorMode,
          readerPhase, readerNs, readerUrl, readerVaultRev>>

ClearAdminScratch(a) ==
    /\ actorTargets' = [actorTargets EXCEPT ![a] = {"cache"}]
    /\ actorReadRev' = [actorReadRev EXCEPT ![a] = InitNsRev]
    /\ actorTargetUrl' = [actorTargetUrl EXCEPT ![a] = "u1"]
    /\ actorMode' = [actorMode EXCEPT ![a] = "rotate"]

TypeOK ==
    /\ nsRev \in [Namespaces -> 0..MaxRev]
    /\ nsUrl \in [Namespaces -> Urls]
    /\ nsVaultRev \in [Namespaces -> 0..MaxRev]
    /\ activeSecretExpected \in [Namespaces -> BOOLEAN]
    /\ vaultSlots \in [Namespaces -> [0..MaxRev -> SlotValues]]
    /\ vaultMutationCount \in 0..MaxVaultOps
    /\ committedVaultOps \in 0..MaxVaultOps
    /\ staleCrossNsCommits \in 0..Cardinality(AdminActors)
    /\ actorPhase \in [Actors -> {"idle", "prepared", "done", "denied", "conflict", "aborted"}]
    /\ actorTargets \in [AdminActors -> TargetSets]
    /\ actorReadRev \in [AdminActors -> [Namespaces -> 0..MaxRev]]
    /\ actorTargetUrl \in [AdminActors -> Urls]
    /\ actorMode \in [AdminActors -> Modes]
    /\ readerPhase \in {"idle", "loaded", "done"}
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
    /\ actorTargets = [a \in AdminActors |-> {"cache"}]
    /\ actorReadRev = [a \in AdminActors |-> InitNsRev]
    /\ actorTargetUrl = [a \in AdminActors |-> "u1"]
    /\ actorMode = [a \in AdminActors |-> "rotate"]
    /\ readerPhase = "idle"
    /\ readerNs = "cache"
    /\ readerUrl = "u1"
    /\ readerVaultRev = 0

\* Read-only principal attempts a write across any target set -> denied with zero mutations.
ReadOnlyAttempt(targets) ==
    /\ actorPhase[ReadOnly] = "idle"
    /\ targets \in TargetSets
    /\ actorPhase' = [actorPhase EXCEPT ![ReadOnly] = "denied"]
    /\ UNCHANGED <<nsRev, nsUrl, nsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps, staleCrossNsCommits,
                   actorTargets, actorReadRev, actorTargetUrl, actorMode,
                   readerPhase, readerNs, readerUrl, readerVaultRev>>

\* Step 1 (outside BEGIN IMMEDIATE): snapshot read across target namespaces + pre-encrypt
\* new/copy-forward payloads in SecretSlotService.prepare_plan with ZERO DB/vault writes.
AdminReadAndPrepare(a, targets, targetUrl, mode) ==
    /\ a \in AdminActors
    /\ actorPhase[a] = "idle"
    /\ targets \in TargetSets
    /\ targetUrl \in Urls
    /\ mode \in Modes
    /\ (mode \in {"clear", "noop_meta"} => targetUrl = "u1")
    /\ (mode = "change_url_no_key" => \E ns \in targets : targetUrl # nsUrl[ns])
    /\ actorTargets' = [actorTargets EXCEPT ![a] = targets]
    /\ actorReadRev' = [actorReadRev EXCEPT ![a] = nsRev]
    /\ actorTargetUrl' = [actorTargetUrl EXCEPT ![a] = targetUrl]
    /\ actorMode' = [actorMode EXCEPT ![a] = mode]
    /\ actorPhase' = [actorPhase EXCEPT ![a] = "prepared"]
    /\ UNCHANGED <<nsRev, nsUrl, nsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps, staleCrossNsCommits,
                   readerPhase, readerNs, readerUrl, readerVaultRev>>

\* Step 2 (inside ONE atomic BEGIN IMMEDIATE transaction):
\*   1) Multi-namespace expected-revision CAS across ALL targets (any stale -> conflict, 0 writes)
\*   2) Apply settings + pre-encrypted vault slots / tombstones atomically; vault_revision
\*      increments IFF a vault slot hook runs in this transaction.
AdminCommitAtomic(a) ==
    /\ a \in AdminActors
    /\ actorPhase[a] = "prepared"
    /\ LET targets == actorTargets[a]
           u == actorTargetUrl[a]
           m == actorMode[a]
           allFresh == \A ns \in targets : actorReadRev[a][ns] = nsRev[ns] /\ nsRev[ns] < MaxRev
           staleSibling == \E ns \in targets : actorReadRev[a][ns] # nsRev[ns]
           ops == IF m = "noop_meta" THEN 0 ELSE Cardinality(targets) IN
       IF ~allFresh
       THEN /\ actorPhase' = [actorPhase EXCEPT ![a] = "conflict"]
            /\ ClearAdminScratch(a)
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
                                IF ns \in targets /\ m = "change_url_no_key" THEN u ELSE nsUrl[ns]]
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
            /\ ClearAdminScratch(a)
            /\ UNCHANGED <<readerPhase, readerNs, readerUrl, readerVaultRev>>

\* Failure (e.g., SecretSlotConflict or hook error) inside BEGIN IMMEDIATE rolls back every
\* namespace and vault slot write atomically.
AdminAbortBeforeCommit(a) ==
    /\ a \in AdminActors
    /\ actorPhase[a] = "prepared"
    /\ \A ns \in actorTargets[a] : actorReadRev[a][ns] = nsRev[ns] /\ nsRev[ns] < MaxRev
    /\ actorMode[a] # "noop_meta"
    /\ actorPhase' = [actorPhase EXCEPT ![a] = "aborted"]
    /\ ClearAdminScratch(a)
    /\ UNCHANGED <<nsRev, nsUrl, nsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps, staleCrossNsCommits,
                   readerPhase, readerNs, readerUrl, readerVaultRev>>

\* Split runtime reader step 1: read (nsUrl[ns], nsVaultRev[ns]) snapshot for one namespace.
ReaderReadSnapshot(ns) ==
    /\ readerPhase = "idle"
    /\ ns \in Namespaces
    /\ readerPhase' = "loaded"
    /\ readerNs' = ns
    /\ readerUrl' = nsUrl[ns]
    /\ readerVaultRev' = nsVaultRev[ns]
    /\ UNCHANGED <<nsRev, nsUrl, nsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps, staleCrossNsCommits,
                   actorPhase, actorTargets, actorReadRev, actorTargetUrl, actorMode>>

\* Split runtime reader step 2: resolve immutable slot captured earlier and finish.
ReaderFetchSlot ==
    /\ readerPhase = "loaded"
    /\ readerPhase' = "done"
    /\ readerNs' = "cache"
    /\ readerUrl' = "u1"
    /\ readerVaultRev' = 0
    /\ UNCHANGED <<nsRev, nsUrl, nsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps, staleCrossNsCommits,
                   actorPhase, actorTargets, actorReadRev, actorTargetUrl, actorMode>>

Done ==
    /\ \A a \in Actors : actorPhase[a] \in {"done", "denied", "conflict", "aborted"}
    /\ readerPhase \in {"idle", "done"}
    /\ UNCHANGED vars

Next ==
    \/ \E t \in TargetSets : ReadOnlyAttempt(t)
    \/ \E a \in AdminActors, t \in TargetSets, u \in Urls, m \in Modes :
           AdminReadAndPrepare(a, t, u, m)
    \/ \E a \in AdminActors : AdminCommitAtomic(a)
    \/ \E a \in AdminActors : AdminAbortBeforeCommit(a)
    \/ \E ns \in Namespaces : ReaderReadSnapshot(ns)
    \/ ReaderFetchSlot
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Safety Invariants (derived directly from mutable protocol state)
\* ---------------------------------------------------------------------------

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
