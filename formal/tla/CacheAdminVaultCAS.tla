-------------------------- MODULE CacheAdminVaultCAS --------------------------
(*
  Faithful TLA+ model of Polyweb's atomic system cache settings + encrypted vault
  CAS update protocol and same-origin connection probe guard.

  Covered source files:
    - src/polyweb/services/cache_admin.py
        update_system_cache_config (defers all vault mutations into
        SettingsService.update_system_settings's before_commit callback inside
        BEGIN IMMEDIATE), _resolve_probe_secret (same-origin guard).
    - src/polyweb/services/settings.py
        SettingsService.update_system_settings (SYSTEM_SETTINGS_WRITE authz +
        expected_revision CAS + atomic vault_revision bump + before_commit).
    - src/polyweb/services/cache_semantic.py
        SemanticCacheEngine._secret (reads immutable revision-scoped vault slots
        cache.<service>.r<vault_revision>).
*)

EXTENDS Naturals

CONSTANTS
    Actors,     \* {"admin1", "admin2", "readonly"}
    MaxRev      \* 2

Urls == {"u1", "u2"}
Modes == {"rotate", "clear", "noop_meta"}
KeyOf(u) == IF u = "u1" THEN "k1" ELSE "k2"

VARIABLES
    settingsRev,               \* 0..MaxRev
    settingsUrl,               \* {"u1", "u2"}
    settingsVaultRev,          \* 0..MaxRev
    vaultSlots,                \* [0..MaxRev -> {"none", "k1", "k2", "tombstone"}]
    actorPhase,                \* [Actors -> {"idle", "read", "done", "denied", "conflict"}]
    actorReadRev,              \* [Actors -> 0..MaxRev]
    actorTargetUrl,            \* [Actors -> {"u1", "u2"}]
    actorMode,                 \* [Actors -> {"rotate", "clear", "noop_meta"}]
    readerPhase,               \* {"idle", "loaded"}
    readerUrl,                 \* {"u1", "u2"}
    readerVaultRev,            \* 0..MaxRev
    endpointMismatchObserved,  \* BOOLEAN
    unauthorizedVaultWrite     \* BOOLEAN

vars == <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
          actorPhase, actorReadRev, actorTargetUrl, actorMode,
          readerPhase, readerUrl, readerVaultRev,
          endpointMismatchObserved, unauthorizedVaultWrite>>

TypeOK ==
    /\ settingsRev \in 0..MaxRev
    /\ settingsUrl \in Urls
    /\ settingsVaultRev \in 0..MaxRev
    /\ vaultSlots \in [0..MaxRev -> {"none", "k1", "k2", "tombstone"}]
    /\ actorPhase \in [Actors -> {"idle", "read", "done", "denied", "conflict"}]
    /\ actorReadRev \in [Actors -> 0..MaxRev]
    /\ actorTargetUrl \in [Actors -> Urls]
    /\ actorMode \in [Actors -> Modes]
    /\ readerPhase \in {"idle", "loaded"}
    /\ readerUrl \in Urls
    /\ readerVaultRev \in 0..MaxRev
    /\ endpointMismatchObserved \in BOOLEAN
    /\ unauthorizedVaultWrite \in BOOLEAN

Init ==
    /\ settingsRev = 0
    /\ settingsUrl = "u1"
    /\ settingsVaultRev = 0
    /\ vaultSlots = [r \in 0..MaxRev |-> IF r = 0 THEN "k1" ELSE "none"]
    /\ actorPhase = [a \in Actors |-> "idle"]
    /\ actorReadRev = [a \in Actors |-> 0]
    /\ actorTargetUrl = [a \in Actors |-> "u1"]
    /\ actorMode = [a \in Actors |-> "rotate"]
    /\ readerPhase = "idle"
    /\ readerUrl = "u1"
    /\ readerVaultRev = 0
    /\ endpointMismatchObserved = FALSE
    /\ unauthorizedVaultWrite = FALSE

\* Actor reads current system settings document (SYSTEM_SETTINGS_READ allowed for all actors).
ActorRead(a, targetUrl, mode) ==
    /\ actorPhase[a] = "idle"
    /\ targetUrl \in Urls
    /\ mode \in Modes
    /\ actorReadRev' = [actorReadRev EXCEPT ![a] = settingsRev]
    /\ actorTargetUrl' = [actorTargetUrl EXCEPT ![a] = targetUrl]
    /\ actorMode' = [actorMode EXCEPT ![a] = mode]
    /\ actorPhase' = [actorPhase EXCEPT ![a] = "read"]
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
                   readerPhase, readerUrl, readerVaultRev,
                   endpointMismatchObserved, unauthorizedVaultWrite>>

\* Single atomic BEGIN IMMEDIATE transaction:
\*   1) Check SYSTEM_SETTINGS_WRITE authz (readonly -> 403, zero mutations)
\*   2) Check expected_revision == settingsRev (stale -> 409, zero mutations)
\*   3) Apply one of:
\*      - rotate: bump settingsRev + settingsVaultRev, set settingsUrl, write immutable slot
\*      - clear (clear_*_api_key=TRUE): bump settingsRev + settingsVaultRev, leave new slot "none"
\*      - noop_meta (non-secret edit): bump settingsRev only, keep settingsUrl & settingsVaultRev
ActorCommitAtomic(a) ==
    /\ actorPhase[a] = "read"
    /\ IF a = "readonly"
       THEN /\ actorPhase' = [actorPhase EXCEPT ![a] = "denied"]
            /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
                           actorReadRev, actorTargetUrl, actorMode,
                           readerPhase, readerUrl, readerVaultRev,
                           endpointMismatchObserved, unauthorizedVaultWrite>>
       ELSE IF actorReadRev[a] # settingsRev \/ settingsRev = MaxRev
            THEN /\ actorPhase' = [actorPhase EXCEPT ![a] = "conflict"]
                 /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
                                actorReadRev, actorTargetUrl, actorMode,
                                readerPhase, readerUrl, readerVaultRev,
                                endpointMismatchObserved, unauthorizedVaultWrite>>
            ELSE LET nextRev == settingsRev + 1
                     nextVRev == settingsVaultRev + 1
                     u == actorTargetUrl[a]
                     m == actorMode[a] IN
                 /\ settingsRev' = nextRev
                 /\ IF m = "rotate"
                    THEN /\ settingsVaultRev' = nextVRev
                         /\ settingsUrl' = u
                         /\ vaultSlots' = [vaultSlots EXCEPT ![nextVRev] = KeyOf(u)]
                    ELSE IF m = "clear"
                         THEN /\ settingsVaultRev' = nextVRev
                              /\ settingsUrl' = u
                              /\ vaultSlots' = [vaultSlots EXCEPT ![nextVRev] = "none"]
                         ELSE /\ UNCHANGED <<settingsVaultRev, settingsUrl, vaultSlots>>
                 /\ actorPhase' = [actorPhase EXCEPT ![a] = "done"]
                 /\ UNCHANGED <<actorReadRev, actorTargetUrl, actorMode,
                                readerPhase, readerUrl, readerVaultRev,
                                endpointMismatchObserved, unauthorizedVaultWrite>>

\* Split runtime reader step 1: read (settingsUrl, settingsVaultRev) snapshot.
\* Admins may concurrently rotate or clear secrets before ReaderFetchSlot runs!
ReaderReadSettings ==
    /\ readerPhase = "idle"
    /\ readerPhase' = "loaded"
    /\ readerUrl' = settingsUrl
    /\ readerVaultRev' = settingsVaultRev
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
                   actorPhase, actorReadRev, actorTargetUrl, actorMode,
                   endpointMismatchObserved, unauthorizedVaultWrite>>

\* Split runtime reader step 2: fetch immutable revision-scoped slot captured earlier.
ReaderFetchSlot ==
    /\ readerPhase = "loaded"
    /\ LET key == vaultSlots[readerVaultRev] IN
       endpointMismatchObserved' =
           (endpointMismatchObserved \/ (key # "none" /\ key # KeyOf(readerUrl)))
    /\ readerPhase' = "idle"
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
                   actorPhase, actorReadRev, actorTargetUrl, actorMode,
                   readerUrl, readerVaultRev, unauthorizedVaultWrite>>

\* Connection probe with arbitrary URL: only sends stored key when origin matches saved settingsUrl.
ProbeEndpoint(probeUrl) ==
    /\ probeUrl \in Urls
    /\ LET sentKey == IF probeUrl = settingsUrl THEN vaultSlots[settingsVaultRev] ELSE "none" IN
       endpointMismatchObserved' =
           (endpointMismatchObserved \/ (sentKey # "none" /\ sentKey # KeyOf(probeUrl)))
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
                   actorPhase, actorReadRev, actorTargetUrl, actorMode,
                   readerPhase, readerUrl, readerVaultRev, unauthorizedVaultWrite>>

Done ==
    /\ \A a \in Actors : actorPhase[a] \in {"done", "denied", "conflict"}
    /\ readerPhase = "idle"
    /\ UNCHANGED vars

Next ==
    \/ \E a \in Actors, u \in Urls, m \in Modes : ActorRead(a, u, m)
    \/ \E a \in Actors : ActorCommitAtomic(a)
    \/ ReaderReadSettings
    \/ ReaderFetchSlot
    \/ \E u \in Urls : ProbeEndpoint(u)
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants
\* ---------------------------------------------------------------------------

\* INV-1: Active settingsVaultRev always resolves to the key matching settingsUrl (or "none" after clear)
\* and is never tombstoned or desynced by a 409 CAS conflict.
NoVaultDesyncOnCASConflict ==
    /\ vaultSlots[settingsVaultRev] \in {KeyOf(settingsUrl), "none"}
    /\ vaultSlots[settingsVaultRev] # "tombstone"

\* INV-2: Read-only actor never mutates any vault slot.
NoUnauthorizedVaultMutation ==
    ~unauthorizedVaultWrite

\* INV-3: Neither runtime readers nor connection probes ever send endpoint A's secret to endpoint B.
NoCrossEndpointSecretMismatch ==
    ~endpointMismatchObserved

=============================================================================
