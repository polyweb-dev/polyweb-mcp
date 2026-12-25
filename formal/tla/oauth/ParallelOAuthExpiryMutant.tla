--------------------- MODULE ParallelOAuthExpiryMutant ---------------------
EXTENDS ParallelOAuthLifecycle

\* Deliberately permit expiry to disconnect while the holder is completing.
ExpireWithoutLeaseFence ==
    /\ grantStatus = "pending"
    /\ now = MAX_TIME
    /\ tokenGen < MAX_GEN
    /\ grantStatus' = "disconnected"
    /\ tokenGen' = tokenGen + 1
    /\ disconnectedByPoll' = (disconnectedByPoll \/ LeaseLive)
    /\ UNCHANGED <<leaseOwner, leaseUntil, leaseLapsed, pollSawLapse>>
    /\ UNCHANGED <<now, accessExpiresAt, lastPollAt, vendorCodeConsumed,
                   initiatorPermitted, pollPhase, pollGen, rfPhase, rfGen,
                   genRegressed, resurrectedDisconnected, resurrectedRefreshFail,
                   expiredTokenServed, revokedInitiatorConn, approvedFlowKilled>>

MutantNext == Next \/ ExpireWithoutLeaseFence
MutantSpec == Init /\ [][MutantNext]_vars
=============================================================================
