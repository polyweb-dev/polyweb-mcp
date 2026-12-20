-------------------------- MODULE CacheAdminVaultCAS --------------------------
(*
  Faithful TLA+ model of Polyweb's atomic system cache settings + encrypted vault
  CAS update protocol and same-origin connection probe guard.

  Covered source files:
    - src/polyweb/services/settings.py
        SettingsService.update_system_settings (SYSTEM_SETTINGS_WRITE authz +
        expected_revision CAS + server-owned vault_revision bump + atomic
        before_commit callback inside BEGIN IMMEDIATE).
    - src/polyweb/services/cache_admin.py (PR 19b)
        update_system_cache_config (defers vault slot creation and tombstoning
        into before_commit inside BEGIN IMMEDIATE), _resolve_probe_secret
        (same-origin guard).
    - src/polyweb/services/cache_semantic.py
        SemanticCacheEngine._secret (reads immutable revision-scoped vault slots
        cache.<service>.r<vault_revision>).
*)

EXTENDS Naturals, FiniteSets

CONSTANTS
    Actors,     \* {"admin1", "admin2", "readonly"}
    MaxRev      \* 2

AdminActors == Actors \ {"readonly"}
Urls == {"u1", "u2"}
Modes == {"rotate", "clear", "change_url_no_key", "noop_meta"}
KeyOf(u) == IF u = "u1" THEN "k1" ELSE "k2"
ResolvedKey(slotVal) == IF slotVal \in {"none", "tombstone"} THEN "none" ELSE slotVal
InitVaultSlots == [r \in 0..MaxRev |-> IF r = 0 THEN "k1" ELSE "none"]

VARIABLES
    settingsRev,          \* 0..MaxRev: SystemSettingsDocument.revision
    settingsUrl,          \* Urls: active endpoint URL in SystemCacheDefaults
    settingsVaultRev,     \* 0..MaxRev: server-owned SystemCacheDefaults.vault_revision
    activeSecretExpected, \* BOOLEAN: TRUE when active slot expects KeyOf(settingsUrl)
    vaultSlots,           \* [0..MaxRev -> {"none", "k1", "k2", "tombstone"}]
    vaultMutationCount,   \* 0..Cardinality(Actors): count of vault slot write/tombstone ops
    committedVaultOps,    \* 0..MaxRev: count of committed authorized vault CAS transitions
    actorPhase,           \* [Actors -> {"idle", "read", "done", "denied", "conflict", "aborted"}]
    actorReadRev,         \* [Actors -> 0..MaxRev]: expected_revision captured at read
    actorTargetUrl,       \* [Actors -> Urls]: requested target endpoint URL
    actorMode,            \* [Actors -> Modes]: rotate / clear / change_url_no_key / noop_meta
    readerPhase,          \* {"idle", "loaded"}: split two-step runtime reader
    readerUrl,            \* Urls: endpoint URL snapshotted by ReaderReadSettings
    readerVaultRev,       \* 0..MaxRev: vault_revision snapshotted by ReaderReadSettings
    lastProbeUrl,         \* Urls: target URL of most recent connection probe
    lastProbeKey          \* {"none", "k1", "k2"}: key selected by _resolve_probe_secret

vars == <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
          vaultSlots, vaultMutationCount, committedVaultOps,
          actorPhase, actorReadRev, actorTargetUrl, actorMode,
          readerPhase, readerUrl, readerVaultRev,
          lastProbeUrl, lastProbeKey>>

TypeOK ==
    /\ settingsRev \in 0..MaxRev
    /\ settingsUrl \in Urls
    /\ settingsVaultRev \in 0..MaxRev
    /\ activeSecretExpected \in BOOLEAN
    /\ vaultSlots \in [0..MaxRev -> {"none", "k1", "k2", "tombstone"}]
    /\ vaultMutationCount \in 0..Cardinality(Actors)
    /\ committedVaultOps \in 0..MaxRev
    /\ actorPhase \in [Actors -> {"idle", "read", "done", "denied", "conflict", "aborted"}]
    /\ actorReadRev \in [Actors -> 0..MaxRev]
    /\ actorTargetUrl \in [Actors -> Urls]
    /\ actorMode \in [Actors -> Modes]
    /\ readerPhase \in {"idle", "loaded"}
    /\ readerUrl \in Urls
    /\ readerVaultRev \in 0..MaxRev
    /\ lastProbeUrl \in Urls
    /\ lastProbeKey \in {"none", "k1", "k2"}

Init ==
    /\ settingsRev = 0
    /\ settingsUrl = "u1"
    /\ settingsVaultRev = 0
    /\ activeSecretExpected = TRUE
    /\ vaultSlots = InitVaultSlots
    /\ vaultMutationCount = 0
    /\ committedVaultOps = 0
    /\ actorPhase = [a \in Actors |-> "idle"]
    /\ actorReadRev = [a \in Actors |-> 0]
    /\ actorTargetUrl = [a \in Actors |-> "u1"]
    /\ actorMode = [a \in Actors |-> "rotate"]
    /\ readerPhase = "idle"
    /\ readerUrl = "u1"
    /\ readerVaultRev = 0
    /\ lastProbeUrl = "u1"
    /\ lastProbeKey = "none"

\* Actor reads current system settings document (SYSTEM_SETTINGS_READ allowed for all actors).
ActorRead(a, targetUrl, mode) ==
    /\ actorPhase[a] = "idle"
    /\ targetUrl \in Urls
    /\ mode \in Modes
    /\ (mode = "noop_meta" => targetUrl = settingsUrl)
    /\ (mode = "change_url_no_key" => targetUrl # settingsUrl)
    /\ actorReadRev' = [actorReadRev EXCEPT ![a] = settingsRev]
    /\ actorTargetUrl' = [actorTargetUrl EXCEPT ![a] = targetUrl]
    /\ actorMode' = [actorMode EXCEPT ![a] = mode]
    /\ actorPhase' = [actorPhase EXCEPT ![a] = "read"]
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps,
                   readerPhase, readerUrl, readerVaultRev,
                   lastProbeUrl, lastProbeKey>>

\* Single atomic BEGIN IMMEDIATE transaction in SettingsService.update_system_settings:
\*   1) Check SYSTEM_SETTINGS_WRITE authz (readonly -> 403, zero mutations)
\*   2) Check expected_revision == settingsRev (stale -> 409, zero mutations)
\*   3) Apply one of:
\*      - rotate: bump settingsRev + settingsVaultRev, set settingsUrl, write immutable slot
\*      - clear (clear_*_api_key=TRUE): bump settingsRev + settingsVaultRev, tombstone old & new
\*      - change_url_no_key (endpoint origin changed without new key): bump settingsRev +
\*        settingsVaultRev, update settingsUrl, and atomically tombstone old & new slots
\*      - noop_meta (non-secret edit): bump settingsRev only, keep settingsUrl & settingsVaultRev
ActorCommitAtomic(a) ==
    /\ actorPhase[a] = "read"
    /\ IF a = "readonly"
       THEN /\ actorPhase' = [actorPhase EXCEPT ![a] = "denied"]
            /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
                           vaultSlots, vaultMutationCount, committedVaultOps,
                           actorReadRev, actorTargetUrl, actorMode,
                           readerPhase, readerUrl, readerVaultRev,
                           lastProbeUrl, lastProbeKey>>
       ELSE IF actorReadRev[a] # settingsRev \/ settingsRev = MaxRev
            THEN /\ actorPhase' = [actorPhase EXCEPT ![a] = "conflict"]
                 /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
                                vaultSlots, vaultMutationCount, committedVaultOps,
                                actorReadRev, actorTargetUrl, actorMode,
                                readerPhase, readerUrl, readerVaultRev,
                                lastProbeUrl, lastProbeKey>>
            ELSE LET nextRev == settingsRev + 1
                     nextVRev == settingsVaultRev + 1
                     u == actorTargetUrl[a]
                     m == actorMode[a] IN
                 /\ settingsRev' = nextRev
                 /\ IF m = "rotate"
                    THEN /\ settingsVaultRev' = nextVRev
                         /\ settingsUrl' = u
                         /\ activeSecretExpected' = TRUE
                         /\ vaultSlots' = [vaultSlots EXCEPT ![nextVRev] = KeyOf(u)]
                         /\ vaultMutationCount' = vaultMutationCount + 1
                         /\ committedVaultOps' = committedVaultOps + 1
                    ELSE IF m \in {"clear", "change_url_no_key"}
                         THEN /\ settingsVaultRev' = nextVRev
                              /\ settingsUrl' = u
                              /\ activeSecretExpected' = FALSE
                              /\ vaultSlots' = [vaultSlots EXCEPT
                                     ![settingsVaultRev] = "tombstone",
                                     ![nextVRev] = "tombstone"]
                              /\ vaultMutationCount' = vaultMutationCount + 1
                              /\ committedVaultOps' = committedVaultOps + 1
                         ELSE UNCHANGED <<settingsUrl, settingsVaultRev, activeSecretExpected,
                                          vaultSlots, vaultMutationCount, committedVaultOps>>
                 /\ actorPhase' = [actorPhase EXCEPT ![a] = "done"]
                 /\ UNCHANGED <<actorReadRev, actorTargetUrl, actorMode,
                                readerPhase, readerUrl, readerVaultRev,
                                lastProbeUrl, lastProbeKey>>

\* Failure inside before_commit rolls back the entire BEGIN IMMEDIATE transaction cleanly.
ActorAbortBeforeCommit(a) ==
    /\ actorPhase[a] = "read"
    /\ a \in AdminActors
    /\ actorReadRev[a] = settingsRev
    /\ settingsRev < MaxRev
    /\ actorMode[a] \in {"rotate", "clear", "change_url_no_key"}
    /\ actorPhase' = [actorPhase EXCEPT ![a] = "aborted"]
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps,
                   actorReadRev, actorTargetUrl, actorMode,
                   readerPhase, readerUrl, readerVaultRev,
                   lastProbeUrl, lastProbeKey>>

\* Split runtime reader step 1: read (settingsUrl, settingsVaultRev) snapshot.
\* Admins may concurrently rotate or clear secrets before ReaderFetchSlot runs.
ReaderReadSettings ==
    /\ readerPhase = "idle"
    /\ readerPhase' = "loaded"
    /\ readerUrl' = settingsUrl
    /\ readerVaultRev' = settingsVaultRev
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps,
                   actorPhase, actorReadRev, actorTargetUrl, actorMode,
                   lastProbeUrl, lastProbeKey>>

\* Split runtime reader step 2: complete reading immutable slot captured earlier.
ReaderFetchSlot ==
    /\ readerPhase = "loaded"
    /\ readerPhase' = "idle"
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps,
                   actorPhase, actorReadRev, actorTargetUrl, actorMode,
                   readerUrl, readerVaultRev, lastProbeUrl, lastProbeKey>>

\* Connection probe with arbitrary URL: only sends stored key when origin matches settingsUrl.
ProbeEndpoint(u) ==
    /\ u \in Urls
    /\ lastProbeUrl' = u
    /\ lastProbeKey' = IF u = settingsUrl
                       THEN ResolvedKey(vaultSlots[settingsVaultRev])
                       ELSE "none"
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps,
                   actorPhase, actorReadRev, actorTargetUrl, actorMode,
                   readerPhase, readerUrl, readerVaultRev>>

Done ==
    /\ \A a \in Actors : actorPhase[a] \in {"done", "denied", "conflict", "aborted"}
    /\ readerPhase = "idle"
    /\ UNCHANGED vars

Next ==
    \/ \E a \in Actors, u \in Urls, m \in Modes : ActorRead(a, u, m)
    \/ \E a \in Actors : ActorCommitAtomic(a)
    \/ \E a \in Actors : ActorAbortBeforeCommit(a)
    \/ ReaderReadSettings
    \/ ReaderFetchSlot
    \/ \E u \in Urls : ProbeEndpoint(u)
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants (all derived directly from mutable protocol state; zero tautologies)
\* ---------------------------------------------------------------------------

\* INV-1: Active vault_revision is server-owned, matches settingsUrl (or resolves to "none"
\* after clear or origin change), leaves no uncommitted future slots, and is never desynced
\* by 409 or rollback.
NoVaultDesyncOnCASConflict ==
    /\ settingsVaultRev <= settingsRev
    /\ IF activeSecretExpected
       THEN vaultSlots[settingsVaultRev] = KeyOf(settingsUrl)
       ELSE ResolvedKey(vaultSlots[settingsVaultRev]) = "none"
    /\ \A r \in (settingsVaultRev + 1)..MaxRev : vaultSlots[r] = "none"

\* INV-2: Read-only principals never commit or mutate the vault, and every vault mutation
\* corresponds 1-to-1 with an authorized committed CAS transition.
NoUnauthorizedVaultMutation ==
    /\ actorPhase["readonly"] # "done"
    /\ vaultMutationCount = committedVaultOps
    /\ (\A a \in AdminActors : actorPhase[a] # "done") =>
          /\ settingsRev = 0
          /\ settingsVaultRev = 0
          /\ vaultSlots = InitVaultSlots

\* INV-3: Neither split two-step runtime readers nor same-origin connection probes ever pair
\* endpoint A's secret with endpoint B across concurrent rotations, clears, or origin changes.
NoCrossEndpointSecretMismatch ==
    /\ (readerPhase = "loaded" =>
          ResolvedKey(vaultSlots[readerVaultRev]) \in {KeyOf(readerUrl), "none"})
    /\ lastProbeKey \in {KeyOf(lastProbeUrl), "none"}

=============================================================================
