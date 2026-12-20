-------------------- MODULE ParallelOAuthLifecycleMutant --------------------
(*
  MUTATION CHECK for ParallelOAuthLifecycle.

  Deliberately removes the CAS guards in CredentialOAuthGrantRepository.record_tokens
  (src/polyweb/persistence/oauth_grants.py:352-353):
    - Drops `token_generation == expected_token_generation`
    - Drops `status != 'disconnected'`

  Expected TLC result: MUST FAIL on invariant `DisconnectedNeverResurrected` (proving TLC
  catches late refresh writes resurrecting a disconnected grant when the CAS guard is removed).
*)

EXTENDS Naturals

CONSTANTS
    Refreshes,
    MAX_GEN

VARIABLES
    grantStatus,
    tokenGen,
    rfPhase,
    rfGen,
    resurrectedDisconnected

vars == <<grantStatus, tokenGen, rfPhase, rfGen, resurrectedDisconnected>>

TypeOK ==
    /\ grantStatus \in {"connected", "disconnected"}
    /\ tokenGen \in 1..MAX_GEN
    /\ rfPhase \in [Refreshes -> {"idle", "got_tokens", "done"}]
    /\ rfGen \in [Refreshes -> 0..MAX_GEN]
    /\ resurrectedDisconnected \in BOOLEAN

Init ==
    /\ grantStatus = "connected"
    /\ tokenGen = 1
    /\ rfPhase = [rf \in Refreshes |-> "idle"]
    /\ rfGen = [rf \in Refreshes |-> 0]
    /\ resurrectedDisconnected = FALSE

RefreshFetchTokens(rf) ==
    /\ rfPhase[rf] = "idle"
    /\ grantStatus = "connected"
    /\ rfGen' = [rfGen EXCEPT ![rf] = tokenGen]
    /\ rfPhase' = [rfPhase EXCEPT ![rf] = "got_tokens"]
    /\ UNCHANGED <<grantStatus, tokenGen, resurrectedDisconnected>>

Disconnect ==
    /\ grantStatus = "connected"
    /\ tokenGen < MAX_GEN
    /\ grantStatus' = "disconnected"
    /\ tokenGen' = tokenGen + 1
    /\ UNCHANGED <<rfPhase, rfGen, resurrectedDisconnected>>

\* BROKEN MUTANT: record_tokens writes 'connected' WITHOUT checking status != disconnected or tokenGen == rfGen
RefreshStoreTokensNoCAS(rf) ==
    /\ rfPhase[rf] = "got_tokens"
    /\ tokenGen < MAX_GEN
    /\ resurrectedDisconnected' = (resurrectedDisconnected \/ grantStatus = "disconnected")
    /\ grantStatus' = "connected"
    /\ tokenGen' = tokenGen + 1
    /\ rfPhase' = [rfPhase EXCEPT ![rf] = "done"]
    /\ UNCHANGED <<rfGen>>

Done ==
    /\ ((\A rf \in Refreshes : rfPhase[rf] = "done")
        \/ (grantStatus = "disconnected" /\ \A rf \in Refreshes : rfPhase[rf] \in {"idle", "done"}))
    /\ UNCHANGED vars

Next ==
    \/ \E rf \in Refreshes : RefreshFetchTokens(rf)
    \/ Disconnect
    \/ \E rf \in Refreshes : RefreshStoreTokensNoCAS(rf)
    \/ Done

Spec == Init /\ [][Next]_vars

\* Target invariant that MUST FAIL on this mutant
DisconnectedNeverResurrected ==
    ~resurrectedDisconnected

=============================================================================
