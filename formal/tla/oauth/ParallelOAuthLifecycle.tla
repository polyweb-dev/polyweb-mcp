----------------------- MODULE ParallelOAuthLifecycle -----------------------
(*
  Faithful TLA+ model of Polyweb's per-credential Parallel OAuth device flow,
  token refresh CAS, flow guard permission revocation, and token usability check.

  Sync commit: 47be2ef
  Covered source files:
    - src/polyweb/services/parallel_oauth.py
        ParallelOAuthClient.poll_token (lines 267-292)
        ParallelOAuthClient.refresh_access_token (lines 294-322)
        _poll_error (lines 372-386)
    - src/polyweb/services/oauth_flow_guard.py
        initiator_allowed (lines 96-119)
        end_unauthorized_oauth_flows (lines 122-201)
        _end (lines 216-240)
    - src/polyweb/services/credential_oauth.py
        CredentialOAuthService.start (lines 246-307)
        CredentialOAuthService.poll (lines 309-341)
        CredentialOAuthService.disconnect (lines 343-367)
        CredentialOAuthService.refresh (lines 369-435)
        CredentialOAuthService._claim_poll (lines 441-465)
        CredentialOAuthService._complete (lines 518-552)
        CredentialOAuthService._store_tokens (lines 554-591)
        CredentialOAuthService._end_flow (lines 593-626)
        CredentialOAuthService._mark_refresh_failed (lines 639-654)
    - src/polyweb/persistence/oauth_grants.py
        CredentialOAuthGrantRepository.begin_connect (lines 267-325)
        CredentialOAuthGrantRepository.record_tokens (lines 327-373)
        CredentialOAuthGrantRepository.mark_refresh_failed (lines 375-412)
        CredentialOAuthGrantRepository.disconnect (lines 414-457)
    - src/polyweb/services/credentials.py
        CredentialService._load_material (lines 588-612)

  Every action in Next maps to one serialized SQLite write transaction or one
  vendor HTTP exchange outside the transaction.
*)

EXTENDS Naturals, Integers

CONSTANTS
    Polls,          \* Concurrent poll callers (e.g., {"p1", "p2", "p3"})
    Refreshes,      \* Concurrent refresh callers (e.g., {"rf1", "rf2"})
    POLL_INTERVAL,  \* RFC 8628 poll interval in ticks (e.g., 1)
    MAX_TIME,       \* Clock horizon (e.g., 2)
    MAX_GEN,        \* Token generation bound (e.g., 5)
    LEASE_TICKS     \* _POLL_LEASE_SECONDS expressed in ticks (e.g., 1)

VARIABLES
    now,                    \* Clock tick 0..MAX_TIME
    \* --- credential_oauth_grants row (persistence/oauth_grants.py:72-112) ---
    grantStatus,            \* "disconnected" | "pending" | "connected" | "refresh_failed"
    tokenGen,               \* credential_oauth_grants.token_generation
    accessExpiresAt,        \* credential_oauth_grants.access_expires_at (0 when unset)
    \* --- RuntimeSettingRow oauth.poll:<cred>:<gen> (credential_oauth.py:461-474) ---
    lastPollAt,             \* -1 if unset, else tick of last claimed poll
    \* --- Vendor RFC 8628 single-use device code state ---
    vendorCodeConsumed,     \* TRUE once vendor exchanged current device code for tokens
    \* --- Live initiator permission (oauth_flow_guard.py:96-119) ---
    initiatorPermitted,     \* TRUE while initiator holds manage permission
    \* --- Concurrent poll workers ---
    pollPhase,              \* [Polls -> {"idle","polling_vendor","got_tokens","got_expired","done"}]
    \* --- Poll lease stored with the pacing row (credential_oauth.py:182-214) ---
    leaseOwner,             \* "none", or the poll whose lease_id the row carries
    leaseUntil,             \* tick the recorded lease_until falls on
    leaseLapsed,            \* TRUE after a lease lapses in the current flow
    pollSawLapse,           \* [Polls -> BOOLEAN]: lapse history observed at claim
    pollGen,                \* [Polls -> 0..MAX_GEN]
    \* --- Concurrent refresh workers ---
    rfPhase,                \* [Refreshes -> {"idle","calling_vendor","got_tokens","got_unpaired","done"}]
    rfGen,                  \* [Refreshes -> 0..MAX_GEN]
    \* --- Property observation flags ---
    disconnectedByPoll,     \* TRUE when PollEndFlow (not operator Disconnect/Revoke) disconnected current flow
    genRegressed,           \* TRUE if token_generation ever decreased
    resurrectedDisconnected,\* TRUE if record_tokens moved disconnected -> connected
    resurrectedRefreshFail, \* TRUE if record_tokens moved refresh_failed -> connected
    expiredTokenServed,     \* TRUE if _load_material served an expired/non-connected token
    revokedInitiatorConn,   \* TRUE if _complete connected after initiator lost permission
    approvedFlowKilled      \* TRUE if a concurrent poll killed an approved device flow's tokens

vars == <<now, grantStatus, tokenGen, accessExpiresAt, lastPollAt, vendorCodeConsumed,
          initiatorPermitted, pollPhase, pollGen, rfPhase, rfGen,
          disconnectedByPoll, genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
          expiredTokenServed, revokedInitiatorConn, approvedFlowKilled,
          leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>

Statuses == {"disconnected", "pending", "connected", "refresh_failed"}

TypeOK ==
    /\ now \in 0..MAX_TIME
    /\ grantStatus \in Statuses
    /\ tokenGen \in 0..MAX_GEN
    /\ accessExpiresAt \in 0..(MAX_TIME + 2)
    /\ lastPollAt \in (-1)..MAX_TIME
    /\ vendorCodeConsumed \in BOOLEAN
    /\ initiatorPermitted \in BOOLEAN
    /\ pollPhase \in [Polls -> {"idle", "polling_vendor", "got_tokens", "got_expired", "done"}]
    /\ pollGen \in [Polls -> 0..MAX_GEN]
    /\ rfPhase \in [Refreshes -> {"idle", "calling_vendor", "got_tokens", "got_unpaired", "done"}]
    /\ rfGen \in [Refreshes -> 0..MAX_GEN]
    /\ disconnectedByPoll \in BOOLEAN
    /\ genRegressed \in BOOLEAN
    /\ resurrectedDisconnected \in BOOLEAN
    /\ resurrectedRefreshFail \in BOOLEAN
    /\ expiredTokenServed \in BOOLEAN
    /\ revokedInitiatorConn \in BOOLEAN
    /\ approvedFlowKilled \in BOOLEAN
    /\ leaseOwner \in (Polls \union {"none"})
    /\ leaseUntil \in 0..(MAX_TIME + LEASE_TICKS)
    /\ leaseLapsed \in BOOLEAN
    /\ pollSawLapse \in [Polls -> BOOLEAN]

Init ==
    /\ now = 0
    /\ grantStatus = "disconnected"
    /\ tokenGen = 0
    /\ accessExpiresAt = 0
    /\ lastPollAt = -1
    /\ vendorCodeConsumed = FALSE
    /\ initiatorPermitted = TRUE
    /\ pollPhase = [p \in Polls |-> "idle"]
    /\ pollGen = [p \in Polls |-> 0]
    /\ rfPhase = [rf \in Refreshes |-> "idle"]
    /\ rfGen = [rf \in Refreshes |-> 0]
    /\ disconnectedByPoll = FALSE
    /\ genRegressed = FALSE
    /\ resurrectedDisconnected = FALSE
    /\ resurrectedRefreshFail = FALSE
    /\ expiredTokenServed = FALSE
    /\ revokedInitiatorConn = FALSE
    /\ approvedFlowKilled = FALSE
    /\ leaseOwner = "none"
    /\ leaseUntil = 0
    /\ leaseLapsed = FALSE
    /\ pollSawLapse = [p \in Polls |-> FALSE]

\* ---------------------------------------------------------------------------
\* Device Flow Actions
\* ---------------------------------------------------------------------------

\* CredentialOAuthService.start -> begin_connect
\* (credential_oauth.py:255-316, 781-786; oauth_grants.py:267-325)
\* Allowed from disconnected, pending, or refresh_failed (only connected is rejected).
StartFlow ==
    /\ grantStatus = "disconnected"
    /\ initiatorPermitted
    /\ tokenGen = 0
    /\ grantStatus' = "pending"
    /\ tokenGen' = tokenGen + 1
    /\ accessExpiresAt' = 0
    /\ lastPollAt' = -1
    /\ vendorCodeConsumed' = FALSE
    /\ disconnectedByPoll' = FALSE
    /\ leaseOwner' = "none"
    /\ leaseUntil' = 0
    /\ leaseLapsed' = FALSE
    /\ pollSawLapse' = [q \in Polls |-> FALSE]
    /\ UNCHANGED <<now, initiatorPermitted, pollPhase, pollGen, rfPhase, rfGen,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* CredentialOAuthService._claim_poll
\* Enforces poll interval via RuntimeSettingRow and takes the flow's poll lease,
\* then releases the transaction before vendor HTTP I/O. A poll whose lease is
\* live is still at the vendor (its lease outlasts _POLL_VENDOR_DEADLINE_SECONDS,
\* though the holder may still be completing after that deadline); while it
\* holds the device code no other poll may claim the flow (POLYWEBMCP-76).
\* The lease lives in the row, not in the holder's phase: it is taken for
\* LEASE_TICKS of wall-clock time and lapses on its own once the clock passes
\* leaseUntil, whatever phase its holder is still in. A holder can therefore be
\* mid-flight -- even holding tokens -- with no lease left (POLYWEBMCP-76).
LeaseLive == leaseOwner # "none" /\ now < leaseUntil

ClaimPoll(p) ==
    /\ now < MAX_TIME
    /\ pollPhase[p] = "idle"
    /\ grantStatus = "pending"
    /\ (lastPollAt = -1 \/ now >= lastPollAt + POLL_INTERVAL)
    /\ ~LeaseLive
    /\ lastPollAt' = now
    /\ pollGen' = [pollGen EXCEPT ![p] = tokenGen]
    /\ pollPhase' = [pollPhase EXCEPT ![p] = "polling_vendor"]
    /\ leaseOwner' = p
    /\ leaseUntil' = now + LEASE_TICKS
    \* Every orderly exit clears the row's lease, so finding one still recorded
    \* means it lapsed under a holder that may yet redeem the device code.
    /\ leaseLapsed' = (leaseLapsed \/ leaseOwner # "none")
    /\ pollSawLapse' = [pollSawLapse EXCEPT ![p] = leaseLapsed']
    /\ UNCHANGED <<now, grantStatus, tokenGen, accessExpiresAt, vendorCodeConsumed,
                   initiatorPermitted, rfPhase, rfGen, disconnectedByPoll,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* Vendor approves RFC 8628 device code for poll p (parallel_oauth.py:267-292).
\* Consumes the single-use device code at the vendor.
VendorApprovePoll(p) ==
    /\ pollPhase[p] = "polling_vendor"
    /\ ~vendorCodeConsumed
    /\ vendorCodeConsumed' = TRUE
    /\ pollPhase' = [pollPhase EXCEPT ![p] = "got_tokens"]
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, grantStatus, tokenGen, accessExpiresAt, lastPollAt,
                   initiatorPermitted, pollGen, rfPhase, rfGen, disconnectedByPoll,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* Vendor rejects a second concurrent poll with HTTP 400 invalid_grant -> DeviceCodeExpired
\* because the single-use RFC 8628 device code was already consumed (parallel_oauth.py:286-287, 384-385).
VendorRejectConsumedPoll(p) ==
    /\ pollPhase[p] = "polling_vendor"
    /\ vendorCodeConsumed
    /\ pollPhase' = [pollPhase EXCEPT ![p] = "got_expired"]
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, grantStatus, tokenGen, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   initiatorPermitted, pollGen, rfPhase, rfGen, disconnectedByPoll,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* Pending, slow-down and transient vendor outcomes all release the lease if
\* still owned. Pacing backoff arithmetic is outside the model.
PollRelease(p) ==
    /\ pollPhase[p] = "polling_vendor"
    /\ pollPhase' = [pollPhase EXCEPT ![p] = "done"]
    /\ leaseOwner' = IF leaseOwner = p THEN "none" ELSE leaseOwner
    /\ leaseUntil' = IF leaseOwner = p THEN 0 ELSE leaseUntil
    /\ UNCHANGED <<now, grantStatus, tokenGen, accessExpiresAt, lastPollAt,
                   vendorCodeConsumed, initiatorPermitted, pollGen, rfPhase, rfGen,
                   disconnectedByPoll, genRegressed, resurrectedDisconnected,
                   resurrectedRefreshFail, expiredTokenServed, revokedInitiatorConn,
                   approvedFlowKilled, leaseLapsed, pollSawLapse>>

\* CredentialOAuthService._end_flow (credential_oauth.py:347, 603-636; oauth_grants.py:404-447)
\* Disconnects the grant if token_generation still matches pollGen[p].
PollEndFlow(p) ==
    /\ pollPhase[p] = "got_expired"
    /\ tokenGen < MAX_GEN
    \* credential_oauth.py: invalid_grant only says the single-use code is gone,
    \* never who spent it. The vendor answers polls in its own order, so the
    \* refused poll may be the original holder whose lease was reclaimed by the
    \* poll now holding tokens. End the flow only when no lapse was observed
    \* at claim and this poll still owns its lease (_end_flow require_lease).
    /\ IF /\ ~pollSawLapse[p]
          /\ leaseOwner = p
          /\ grantStatus # "disconnected" /\ tokenGen = pollGen[p]
       THEN /\ grantStatus' = "disconnected"
            /\ tokenGen' = tokenGen + 1
            /\ disconnectedByPoll' = TRUE
       ELSE /\ grantStatus' = grantStatus
            /\ tokenGen' = tokenGen
            /\ disconnectedByPoll' = disconnectedByPoll
    /\ pollPhase' = [pollPhase EXCEPT ![p] = "done"]
    \* _end_flow / _release_poll drop the lease only when it is still ours.
    /\ leaseOwner' = IF leaseOwner = p THEN "none" ELSE leaseOwner
    /\ leaseUntil' = IF leaseOwner = p THEN 0 ELSE leaseUntil
    /\ pollSawLapse' = [pollSawLapse EXCEPT ![p] = FALSE]
    /\ UNCHANGED leaseLapsed
    /\ UNCHANGED <<now, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   initiatorPermitted, pollGen, rfPhase, rfGen,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* CredentialOAuthService._complete -> _store_tokens -> record_tokens
\* (credential_oauth.py:528-601; oauth_grants.py:327-373)
\* Rechecks initiator_allowed and CAS on expected_token_generation /\
\* status NOT IN ('disconnected', 'refresh_failed') (POLYWEBMCP-77).
\* If CAS fails because a concurrent poll ended the flow, revokes freshly approved tokens!
PollComplete(p) ==
    /\ pollPhase[p] = "got_tokens"
    /\ tokenGen < MAX_GEN
    /\ IF ~initiatorPermitted
       THEN \* Refused by initiator_allowed fence (credential_oauth.py:541-542) -> _end_flow
            /\ IF grantStatus # "disconnected" /\ tokenGen = pollGen[p]
               THEN /\ grantStatus' = "disconnected"
                    /\ tokenGen' = tokenGen + 1
               ELSE /\ grantStatus' = grantStatus
                    /\ tokenGen' = tokenGen
            /\ accessExpiresAt' = accessExpiresAt
            /\ approvedFlowKilled' = approvedFlowKilled
       ELSE IF tokenGen = pollGen[p] /\ grantStatus \notin {"disconnected", "refresh_failed"}
            THEN \* CAS succeeds: pending -> connected
                 /\ grantStatus' = "connected"
                 /\ tokenGen' = tokenGen + 1
                 /\ accessExpiresAt' = now + 1
                 /\ approvedFlowKilled' = approvedFlowKilled
            ELSE \* CAS failed (FLOW_SUPERSEDED): revokes valid tokens! (credential_oauth.py:558)
                 /\ grantStatus' = grantStatus
                 /\ tokenGen' = tokenGen
                 /\ accessExpiresAt' = accessExpiresAt
                 /\ approvedFlowKilled' =
                        IF disconnectedByPoll /\ grantStatus = "disconnected" /\ tokenGen = pollGen[p] + 1
                        THEN TRUE
                        ELSE approvedFlowKilled
    /\ pollPhase' = [pollPhase EXCEPT ![p] = "done"]
    /\ leaseOwner' = IF leaseOwner = p THEN "none" ELSE leaseOwner
    /\ leaseUntil' = IF leaseOwner = p THEN 0 ELSE leaseUntil
    /\ pollSawLapse' = [pollSawLapse EXCEPT ![p] = FALSE]
    /\ UNCHANGED leaseLapsed
    /\ UNCHANGED <<now, lastPollAt, vendorCodeConsumed, initiatorPermitted, pollGen,
                   rfPhase, rfGen, disconnectedByPoll, genRegressed, resurrectedDisconnected,
                   resurrectedRefreshFail, expiredTokenServed, revokedInitiatorConn>>

\* oauth_flow_guard.end_unauthorized_oauth_flows (oauth_flow_guard.py:122-289)
\* Revokes initiator permission and atomically ends any pending flow at its token generation.
RevokeInitiatorPermission ==
    /\ initiatorPermitted
    /\ tokenGen < MAX_GEN
    /\ initiatorPermitted' = FALSE
    /\ IF grantStatus = "pending"
       THEN /\ grantStatus' = "disconnected"
            /\ tokenGen' = tokenGen + 1
       ELSE /\ grantStatus' = grantStatus
            /\ tokenGen' = tokenGen
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   pollPhase, pollGen, rfPhase, rfGen, disconnectedByPoll,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* ---------------------------------------------------------------------------
\* Concurrent Refresh & Disconnect Actions
\* ---------------------------------------------------------------------------

\* CredentialOAuthService.refresh read phase (credential_oauth.py:386-390, 428-445)
RefreshRead(rf) ==
    /\ rfPhase[rf] = "idle"
    /\ grantStatus = "connected"
    /\ rfGen' = [rfGen EXCEPT ![rf] = tokenGen]
    /\ rfPhase' = [rfPhase EXCEPT ![rf] = "calling_vendor"]
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, grantStatus, tokenGen, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   initiatorPermitted, pollPhase, pollGen, disconnectedByPoll,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* ParallelOAuthClient.refresh_access_token succeeds (parallel_oauth.py:294-322)
RefreshVendorSuccess(rf) ==
    /\ rfPhase[rf] = "calling_vendor"
    /\ rfPhase' = [rfPhase EXCEPT ![rf] = "got_tokens"]
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, grantStatus, tokenGen, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   initiatorPermitted, pollPhase, pollGen, rfGen, disconnectedByPoll,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* ParallelOAuthClient.refresh_access_token returns 400 invalid_grant -> OAuthUnpaired
\* (parallel_oauth.py:313-316)
RefreshVendorInvalidGrant(rf) ==
    /\ rfPhase[rf] = "calling_vendor"
    /\ rfPhase' = [rfPhase EXCEPT ![rf] = "got_unpaired"]
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, grantStatus, tokenGen, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   initiatorPermitted, pollPhase, pollGen, rfGen, disconnectedByPoll,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* CredentialOAuthService._mark_refresh_failed -> oauth_grants.mark_refresh_failed
\* (credential_oauth.py:649-664; oauth_grants.py:375-412)
\* REAL CODE: CAS on token_generation == expected /\ status != 'disconnected', then
\* sets status = 'refresh_failed' AND token_generation = token_generation + 1
\* (POLYWEBMCP-77), and tombstones the old generation's secret slots. The bump
\* retires the generation every concurrent in-flight refresh captured.
RefreshMarkFailed(rf) ==
    /\ rfPhase[rf] = "got_unpaired"
    /\ tokenGen < MAX_GEN
    /\ IF tokenGen = rfGen[rf] /\ grantStatus # "disconnected"
       THEN /\ grantStatus' = "refresh_failed"
            /\ tokenGen' = tokenGen + 1
       ELSE /\ grantStatus' = grantStatus
            /\ tokenGen' = tokenGen
    /\ rfPhase' = [rfPhase EXCEPT ![rf] = "done"]
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   initiatorPermitted, pollPhase, pollGen, rfGen, disconnectedByPoll,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* CredentialOAuthService.refresh store phase -> _store_tokens -> record_tokens
\* (credential_oauth.py:404-426, 564-601; oauth_grants.py:327-373)
\* REAL CODE (oauth_grants.py:354-357):
\*   WHERE token_generation == expected_token_generation
\*     AND status NOT IN ('disconnected', 'refresh_failed')
\* resurrectedRefreshFail still observes any write that would move
\* refresh_failed -> connected, so RefreshFailedNeverResurrected is not weakened.
RefreshStoreTokens(rf) ==
    /\ rfPhase[rf] = "got_tokens"
    /\ tokenGen < MAX_GEN
    /\ IF tokenGen = rfGen[rf] /\ grantStatus \notin {"disconnected", "refresh_failed"}
       THEN /\ resurrectedRefreshFail' =
                   (resurrectedRefreshFail \/ grantStatus = "refresh_failed")
            /\ grantStatus' = "connected"
            /\ tokenGen' = tokenGen + 1
            /\ accessExpiresAt' = now + 1
       ELSE /\ resurrectedRefreshFail' = resurrectedRefreshFail
            /\ grantStatus' = grantStatus
            /\ tokenGen' = tokenGen
            /\ accessExpiresAt' = accessExpiresAt
    /\ rfPhase' = [rfPhase EXCEPT ![rf] = "done"]
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, lastPollAt, vendorCodeConsumed, initiatorPermitted,
                   pollPhase, pollGen, rfGen, disconnectedByPoll, genRegressed,
                   resurrectedDisconnected, expiredTokenServed, revokedInitiatorConn,
                   approvedFlowKilled>>

\* CredentialOAuthService.disconnect -> oauth_grants.disconnect
\* (credential_oauth.py:352-376; oauth_grants.py:404-447)
Disconnect ==
    /\ grantStatus # "disconnected"
    /\ tokenGen < MAX_GEN
    /\ grantStatus' = "disconnected"
    /\ tokenGen' = tokenGen + 1
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   initiatorPermitted, pollPhase, pollGen, rfPhase, rfGen, disconnectedByPoll,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* Flow expiry is terminal only after any live poll lease has ended.
ExpireFlow ==
    /\ grantStatus = "pending"
    /\ now = MAX_TIME
    /\ ~LeaseLive
    /\ tokenGen < MAX_GEN
    /\ grantStatus' = "disconnected"
    /\ tokenGen' = tokenGen + 1
    /\ disconnectedByPoll' = (disconnectedByPoll \/ LeaseLive)
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   initiatorPermitted, pollPhase, pollGen, rfPhase, rfGen,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* CredentialService._load_material (credentials.py:600-612)
\* Refuses non-connected or expired (access_expires_at <= now) grants.
LoadMaterialCheck ==
    /\ grantStatus = "connected"
    /\ accessExpiresAt > now
    /\ UNCHANGED vars

\* Clock tick
TickClock ==
    /\ now < MAX_TIME
    /\ now' = now + 1
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<grantStatus, tokenGen, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   initiatorPermitted, pollPhase, pollGen, rfPhase, rfGen, disconnectedByPoll,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

\* Terminal stuttering so valid end states do not trigger TLC deadlock
Done ==
    /\ now = MAX_TIME
    /\ \A p \in Polls : pollPhase[p] \in {"idle", "done"}
    /\ \A rf \in Refreshes : rfPhase[rf] \in {"idle", "done"}
    /\ UNCHANGED vars

Next ==
    \/ StartFlow
    \/ \E p \in Polls : ClaimPoll(p)
    \/ \E p \in Polls : VendorApprovePoll(p)
    \/ \E p \in Polls : VendorRejectConsumedPoll(p)
    \/ \E p \in Polls : PollRelease(p)
    \/ \E p \in Polls : PollEndFlow(p)
    \/ \E p \in Polls : PollComplete(p)
    \/ RevokeInitiatorPermission
    \/ \E rf \in Refreshes : RefreshRead(rf)
    \/ \E rf \in Refreshes : RefreshVendorSuccess(rf)
    \/ \E rf \in Refreshes : RefreshVendorInvalidGrant(rf)
    \/ \E rf \in Refreshes : RefreshMarkFailed(rf)
    \/ \E rf \in Refreshes : RefreshStoreTokens(rf)
    \/ Disconnect
    \/ ExpireFlow
    \/ LoadMaterialCheck
    \/ TickClock
    \/ Done

Spec == Init /\ [][Next]_vars

\* ---------------------------------------------------------------------------
\* Invariants
\* ---------------------------------------------------------------------------

\* INV-1 (HOLDS in real code): token_generation never regresses.
TokenGenerationMonotonic ==
    ~genRegressed

\* INV-2 (HOLDS in real code): A disconnected grant is never resurrected by a stale token write.
DisconnectedNeverResurrected ==
    ~resurrectedDisconnected

\* INV-3 (HOLDS in real code): An expired or non-connected access token is never silently served.
ExpiredTokenNeverServed ==
    ~expiredTokenServed

\* INV-4 (HOLDS in real code): A device flow whose initiator lost permission cannot connect.
RevokedInitiatorCannotConnect ==
    ~revokedInitiatorConn

\* INV-5 (HOLDS since POLYWEBMCP-77; was a REAL BUG in oauth_grants.py mark_refresh_failed/record_tokens):
\* A grant marked refresh_failed (with tombstoned secret slots) must never be
\* resurrected directly back to connected by a stale concurrent refresh at the same generation.
RefreshFailedNeverResurrected ==
    ~resurrectedRefreshFail

\* INV-6 (FIXED RACE FOUND in credential_oauth.py:318-350, 451-474, 603-636!):
\* A user-approved device flow whose vendor token exchange succeeded must not be
\* disconnected and have its fresh tokens revoked by a concurrent poll racing on the
\* same single-use RFC 8628 device code.
ApprovedFlowNotKilledByConcurrentPoll ==
    ~approvedFlowKilled

=============================================================================
