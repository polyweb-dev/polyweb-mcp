---------------- MODULE ParallelOAuthThreePollReachabilityMutant ----------------
EXTENDS ParallelOAuthLifecycle

\* This deliberately false invariant must be violated. A passing run means
\* the configured bounds have stopped exploring three claims in a flow where a lease lapsed.
ThreePollsUnreachable == ~ (leaseLapsed /\ (\A p \in Polls : pollPhase[p] # "idle"))
=============================================================================
