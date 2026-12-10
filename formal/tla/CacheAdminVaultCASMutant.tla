----------------------- MODULE CacheAdminVaultCASMutant -----------------------
(*
  Mutant of CacheAdminVaultCAS reproducing the PR #126 pre-fix bug:
  mutating the single mutable vault slot BEFORE SettingsService.update_system_settings
  checks SYSTEM_SETTINGS_WRITE authz and expected_revision CAS.
  TLC MUST kill this mutant on NoUnauthorizedVaultMutation / NoVaultDesyncOnCASConflict.
*)

EXTENDS Naturals

CONSTANTS
    Actors,
    MaxRev

Urls == {"u1", "u2"}
KeyOf(u) == IF u = "u1" THEN "k1" ELSE "k2"

VARIABLES
    settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
    actorPhase, actorReadRev, actorTargetUrl,
    endpointMismatchObserved, unauthorizedVaultWrite

vars == <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
          actorPhase, actorReadRev, actorTargetUrl,
          endpointMismatchObserved, unauthorizedVaultWrite>>

Init ==
    /\ settingsRev = 0
    /\ settingsUrl = "u1"
    /\ settingsVaultRev = 0
    /\ vaultSlots = [r \in 0..MaxRev |-> IF r = 0 THEN "k1" ELSE "none"]
    /\ actorPhase = [a \in Actors |-> "idle"]
    /\ actorReadRev = [a \in Actors |-> 0]
    /\ actorTargetUrl = [a \in Actors |-> "u1"]
    /\ endpointMismatchObserved = FALSE
    /\ unauthorizedVaultWrite = FALSE

ActorRead(a, targetUrl) ==
    /\ actorPhase[a] = "idle"
    /\ targetUrl \in Urls
    /\ actorReadRev' = [actorReadRev EXCEPT ![a] = settingsRev]
    /\ actorTargetUrl' = [actorTargetUrl EXCEPT ![a] = targetUrl]
    /\ actorPhase' = [actorPhase EXCEPT ![a] = "read"]
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
                   endpointMismatchObserved, unauthorizedVaultWrite>>

\* MUTATION: writes directly to shared slot 0 BEFORE authz & settings CAS!
ActorWriteVaultBeforeCAS(a) ==
    /\ actorPhase[a] = "read"
    /\ vaultSlots' = [vaultSlots EXCEPT ![0] = KeyOf(actorTargetUrl[a])]
    /\ unauthorizedVaultWrite' = (unauthorizedVaultWrite \/ a = "readonly")
    /\ actorPhase' = [actorPhase EXCEPT ![a] = "wrote_vault"]
    /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev,
                   actorReadRev, actorTargetUrl, endpointMismatchObserved>>

ActorTryCAS(a) ==
    /\ actorPhase[a] = "wrote_vault"
    /\ IF a = "readonly"
       THEN /\ actorPhase' = [actorPhase EXCEPT ![a] = "denied"]
            /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
                           actorReadRev, actorTargetUrl,
                           endpointMismatchObserved, unauthorizedVaultWrite>>
       ELSE IF actorReadRev[a] # settingsRev \/ settingsRev = MaxRev
            THEN /\ actorPhase' = [actorPhase EXCEPT ![a] = "conflict"]
                 /\ UNCHANGED <<settingsRev, settingsUrl, settingsVaultRev, vaultSlots,
                                actorReadRev, actorTargetUrl,
                                endpointMismatchObserved, unauthorizedVaultWrite>>
            ELSE /\ settingsRev' = settingsRev + 1
                 /\ settingsUrl' = actorTargetUrl[a]
                 /\ actorPhase' = [actorPhase EXCEPT ![a] = "done"]
                 /\ UNCHANGED <<settingsVaultRev, vaultSlots, actorReadRev, actorTargetUrl,
                                endpointMismatchObserved, unauthorizedVaultWrite>>

Done ==
    /\ \A a \in Actors : actorPhase[a] \in {"done", "denied", "conflict"}
    /\ UNCHANGED vars

Next ==
    \/ \E a \in Actors, u \in Urls : ActorRead(a, u)
    \/ \E a \in Actors : ActorWriteVaultBeforeCAS(a)
    \/ \E a \in Actors : ActorTryCAS(a)
    \/ Done

Spec == Init /\ [][Next]_vars

NoVaultDesyncOnCASConflict ==
    vaultSlots[settingsVaultRev] = KeyOf(settingsUrl)

NoUnauthorizedVaultMutation ==
    ~unauthorizedVaultWrite

=============================================================================
