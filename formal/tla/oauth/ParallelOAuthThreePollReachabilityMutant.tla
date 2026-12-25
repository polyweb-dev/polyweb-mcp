---------------- MODULE ParallelOAuthThreePollReachabilityMutant ----------------
EXTENDS ParallelOAuthLifecycle

\* This deliberately false invariant must be violated. A passing run means
\* the configured bounds have stopped exploring three claims in one flow.
ThreePollsUnreachable == ~ (\A p \in Polls : pollPhase[p] # "idle")
=============================================================================
