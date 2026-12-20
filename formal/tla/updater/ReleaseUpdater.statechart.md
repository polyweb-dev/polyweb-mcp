# ReleaseUpdater Statechart

Plain-English companion to `formal/tla/updater/ReleaseUpdater.tla` covering `src/polyweb/services/release_updater.py`.

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> pending: AdmitJob (under HostUpdaterLock)
    pending --> preflight: ClaimAndPreflight
    preflight --> failed: PreflightFail / CrashPreCutover
    preflight --> quiescing: PreflightPass
    quiescing --> backing_up: QuiesceDone
    quiescing --> failed: BackupFailRecover / Crash (restarts lastVerified without DB restore)
    backing_up --> failed: BackupFailRecover / Crash (restarts lastVerified without DB restore)
    backing_up --> halted_operator_required: BackupFailHalt
    backing_up --> migrating: BackupVerified (resets exposure fence after post-quiesce backup)
    migrating --> starting: MigrationSuccess (persists mayHaveAdmittedWrites=TRUE BEFORE start_stack)
    migrating --> rolling_back: MigrationFail / CrashMidStep (pre-exposure)
    starting --> verifying: StackStarted (containers publish ports; liveWritesPossible=TRUE)
    starting --> rolling_back: StartStackFail / CrashMidStep (post-fence -> halts)
    verifying --> step_verified: VerifyPass (clears unverified checkpoint flag)
    verifying --> rolling_back: VerifyFail / CrashMidStep (post-fence -> halts)
    verifying --> completed: CrashReconcileMidStep (final step full verification passed)
    step_verified --> quiescing: AdvanceNextStep (stepIndex < TargetStep)
    step_verified --> failed: CrashReconcileStepVerifiedIntermediate (preserves Step 1 DB!)
    step_verified --> completed: CompleteFinalize / CrashReconcileStepVerifiedFinal
    rolling_back --> rolled_back: RollbackRestoreAndStart (only if ~mayHaveAdmittedWrites) -> RollbackFinish
    rolling_back --> halted_operator_required: RollbackHalt (post-exposure or rollback error)
```

## Verified Invariants

- **BackupBeforeMigration:** `migrating` is never entered unless writers are quiesced and a durable checkpoint exists for the current `stepIndex` matching `lastVerified`.
- **NoAutoRestoreAfterExposure:** Automatic checkpoint restore never executes after `liveWritesPossible` or `mayHaveAdmittedWrites` is `TRUE` (verified non-vacuous by `ReleaseUpdaterMutant`, which sets `GuardRestore = FALSE` on the shared base module and is killed by TLC).
- **StepMilestoneNeverRegressed:** A crash or failure after Step 1 verified never rolls Step 1's database back to Step 0.
- **CompletedConsistent:** `completed` implies `liveImages = TargetStep`, `liveSchema = TargetStep`, writers running, and host lock released.
- **RolledBackConsistent:** `rolled_back` implies both images and schema match `lastVerified`, writers running, and host lock released.
- **LockReleasedOnTerminal:** Every terminal state releases `HostUpdaterLock`.
