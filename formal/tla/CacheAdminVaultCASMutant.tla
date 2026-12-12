----------------------- MODULE CacheAdminVaultCASMutant -----------------------
(*
  Mutant of CacheAdminVaultCAS reproducing two pre-fix/unsafe vault bugs:
  (1) mutating the active vault slot BEFORE SettingsService.update_system_settings
  checks SYSTEM_SETTINGS_WRITE authorization and expected_revision CAS, and
  (2) changing settingsUrl without a new key (change_url_no_key) without
  tombstoning the old origin's active vault slot.
  Uses the exact same safety invariants as CacheAdminVaultCAS; TLC MUST kill
  this mutant on NoVaultDesyncOnCASConflict / NoUnauthorizedVaultMutation /
  NoCrossEndpointSecretMismatch while TypeOK remains satisfied.
*)

EXTENDS Naturals, FiniteSets

CONSTANTS
    Actors,
    MaxRev

AdminActors == Actors \ {"readonly"}
Urls == {"u1", "u2"}
Modes == {"rotate", "clear", "change_url_no_key", "noop_meta"}
KeyOf(u) == IF u = "u1" THEN "k1" ELSE "k2"
ResolvedKey(slotVal) == IF slotVal \in {"none", "tombstone"} THEN "none" ELSE slotVal
InitVaultSlots == [r \in 0..MaxRev |-> IF r = 0 THEN "k1" ELSE "none"]

VARIABLES
    settingsRev,
    settingsUrl,
    settingsVaultRev,
    activeSecretExpected,
    vaultSlots,
    vaultMutationCount,
    committedVaultOps,
    actorPhase,
    actorReadRev,
    actorTargetUrl,
    actorMode,
    readerPhase,
    readerUrl,
    readerVaultRev,
    lastProbeUrl,
    lastProbeKey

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
    /\ actorPhase \in [Actors -> {"idle", "read", "wrote_vault", "done", "denied", "conflict"}]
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

\* MUTATION: writes directly to shared active slot BEFORE authz & settings CAS!
ActorWriteVaultBeforeCAS(a) ==
    /\ actorPhase[a] = "read"
    /\ actorMode[a] \in {"rotate", "clear"}
    /\ vaultSlots' = [vaultSlots EXCEPT ![settingsVaultRev] =
           IF actorMode[a] = "clear" THEN "tombstone" ELSE KeyOf(actorTargetUrl[a])]
    /\ vaultMutationCount' = vaultMutationCount + 1
    /\ actorPhase' = [actorPhase EXCEPT ![a] = "wrote_vault"]
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
                   committedVaultOps, actorReadRev, actorTargetUrl, actorMode,
                   readerPhase, readerUrl, readerVaultRev,
                   lastProbeUrl, lastProbeKey>>

ActorTryCAS(a) ==
    /\ (actorPhase[a] = "wrote_vault"
        \/ (actorPhase[a] = "read" /\ actorMode[a] \in {"noop_meta", "change_url_no_key"}))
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
            ELSE /\ settingsRev' = settingsRev + 1
                 /\ actorPhase' = [actorPhase EXCEPT ![a] = "done"]
                 /\ IF actorMode[a] = "noop_meta"
                    THEN UNCHANGED <<settingsUrl, activeSecretExpected, committedVaultOps>>
                    ELSE IF actorMode[a] = "change_url_no_key"
                         THEN /\ settingsUrl' = actorTargetUrl[a]
                              /\ UNCHANGED <<activeSecretExpected, committedVaultOps>>
                         ELSE /\ settingsUrl' = actorTargetUrl[a]
                              /\ activeSecretExpected' = (actorMode[a] = "rotate")
                              /\ committedVaultOps' = committedVaultOps + 1
                 /\ UNCHANGED <<settingsVaultRev, vaultSlots, vaultMutationCount,
                                actorReadRev, actorTargetUrl, actorMode,
                                readerPhase, readerUrl, readerVaultRev,
                                lastProbeUrl, lastProbeKey>>

ReaderReadSettings ==
    /\ readerPhase = "idle"
    /\ readerPhase' = "loaded"
    /\ readerUrl' = settingsUrl
    /\ readerVaultRev' = settingsVaultRev
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps,
                   actorPhase, actorReadRev, actorTargetUrl, actorMode,
                   lastProbeUrl, lastProbeKey>>

ReaderFetchSlot ==
    /\ readerPhase = "loaded"
    /\ readerPhase' = "idle"
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, activeSecretExpected,
                   vaultSlots, vaultMutationCount, committedVaultOps,
                   actorPhase, actorReadRev, actorTargetUrl, actorMode,
                   readerUrl, readerVaultRev, lastProbeUrl, lastProbeKey>>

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
    /\ \A a \in Actors : actorPhase[a] \in {"done", "denied", "conflict"}
    /\ readerPhase = "idle"
    /\ UNCHANGED vars

Next ==
    \/ \E a \in Actors, u \in Urls, m \in Modes : ActorRead(a, u, m)
    \/ \E a \in Actors : ActorWriteVaultBeforeCAS(a)
    \/ \E a \in Actors : ActorTryCAS(a)
    \/ ReaderReadSettings
    \/ ReaderFetchSlot
    \/ \E u \in Urls : ProbeEndpoint(u)
    \/ Done

Spec == Init /\ [][Next]_vars

NoVaultDesyncOnCASConflict ==
    /\ settingsVaultRev <= settingsRev
    /\ IF activeSecretExpected
       THEN vaultSlots[settingsVaultRev] = KeyOf(settingsUrl)
       ELSE ResolvedKey(vaultSlots[settingsVaultRev]) = "none"
    /\ \A r \in (settingsVaultRev + 1)..MaxRev : vaultSlots[r] = "none"

NoUnauthorizedVaultMutation ==
    /\ actorPhase["readonly"] # "done"
    /\ vaultMutationCount = committedVaultOps
    /\ (\A a \in AdminActors : actorPhase[a] # "done") =>
          /\ settingsRev = 0
          /\ settingsVaultRev = 0
          /\ vaultSlots = InitVaultSlots

NoCrossEndpointSecretMismatch ==
    /\ (readerPhase = "loaded" =>
          ResolvedKey(vaultSlots[readerVaultRev]) \in {KeyOf(readerUrl), "none"})
    /\ lastProbeKey \in {KeyOf(lastProbeUrl), "none"}

=============================================================================
