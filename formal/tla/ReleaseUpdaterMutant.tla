------------------------- MODULE ReleaseUpdaterMutant -------------------------
(*
 * Single-mutation check sharing the full ReleaseUpdater specification:
 * `ReleaseUpdaterMutant.cfg` sets `GuardRestore = FALSE`, removing ONLY the
 * `~mayHaveAdmittedWrites` rollback guard. TLC MUST kill this mutant on
 * `NoAutoRestoreAfterExposure`.
 *)
EXTENDS ReleaseUpdater
=========================================================================
