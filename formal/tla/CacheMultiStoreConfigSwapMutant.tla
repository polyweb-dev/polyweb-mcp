-------------------- MODULE CacheMultiStoreConfigSwapMutant --------------------
(*
  Mutant of CacheMultiStoreLifecycle reproducing the PR #126 pre-fix bug:
  AdminConfigSwap immediately awaits old.aclose() on the HTTP client while an
  in-flight background worker still holds a reference to it.
  TLC MUST kill this mutant on NoUseAfterCloseOnConfigSwap.
*)

EXTENDS Naturals

CONSTANTS
    Workers,
    MaxVersion

VARIABLES
    l1Present, l1Version, workerPhase, configGen, clientClosed, useAfterClose

vars == <<l1Present, l1Version, workerPhase, configGen, clientClosed, useAfterClose>>

Init ==
    /\ l1Present = FALSE
    /\ l1Version = 0
    /\ workerPhase = [w \in Workers |-> "idle"]
    /\ configGen = 1
    /\ clientClosed = FALSE
    /\ useAfterClose = FALSE

WriteL1AndSpawn(w) ==
    /\ ~clientClosed
    /\ workerPhase[w] = "idle"
    /\ l1Version < MaxVersion
    /\ l1Present' = TRUE
    /\ l1Version' = l1Version + 1
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "embedding"]
    /\ UNCHANGED <<configGen, clientClosed, useAfterClose>>

WorkerEmbed(w) ==
    /\ workerPhase[w] = "embedding"
    /\ useAfterClose' = (useAfterClose \/ clientClosed)
    /\ workerPhase' = [workerPhase EXCEPT ![w] = "done"]
    /\ UNCHANGED <<l1Present, l1Version, configGen, clientClosed>>

\* MUTATION: live config swap closes the HTTP client immediately without draining workers.
AdminConfigSwapClosesClient ==
    /\ ~clientClosed
    /\ configGen < 2
    /\ configGen' = configGen + 1
    /\ clientClosed' = TRUE
    /\ UNCHANGED <<l1Present, l1Version, workerPhase, useAfterClose>>

Done ==
    /\ (clientClosed /\ \A w \in Workers : workerPhase[w] \in {"idle", "done"})
       \/ (\A w \in Workers : workerPhase[w] = "done")
    /\ UNCHANGED vars

Next ==
    \/ \E w \in Workers : WriteL1AndSpawn(w)
    \/ \E w \in Workers : WorkerEmbed(w)
    \/ AdminConfigSwapClosesClient
    \/ Done

Spec == Init /\ [][Next]_vars

NoUseAfterCloseOnConfigSwap == ~useAfterClose

=============================================================================
