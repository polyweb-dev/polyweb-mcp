------------------------- MODULE ReleaseUpdater -------------------------
(*
 * Faithful TLA+ specification of Polyweb's host release updater
 * (src/polyweb/services/release_updater.py).
 *
 * Models a 2-step sequential upgrade (version 0 -> 1 -> 2), serialized
 * admission and execution under one host lock, pre-cutover backup
 * checkpointing, target-image migration, stack start & verification,
 * crash/restart reconciliation at EVERY active phase (including step_verified
 * and rolling_back after write-exposure persistence), pre-exposure automatic
 * rollback, and post-exposure refusal (halted_operator_required).
 *
 * `GuardRestore` is TRUE in production (`ReleaseUpdater.cfg`) and FALSE in
 * `ReleaseUpdaterMutant.cfg` so TLC proves that removing the durable
 * `~mayHaveAdmittedWrites` fence causes `NoAutoRestoreAfterExposure` to fail.
 *)
EXTENDS Naturals

CONSTANTS TargetStep, GuardRestore

VARIABLES
    lockHeld,                \* BOOLEAN: OS host lock held
    jobStatus,               \* Durable job status in fsynced journal
    stepIndex,               \* 0..TargetStep: current step being executed (1..TargetStep during run)
    lastVerified,            \* 0..TargetStep: last fully verified release milestone
    liveImages,              \* 0..TargetStep: running container image digest version
    liveSchema,              \* 0..TargetStep: live Alembic schema revision in /data
    writersStopped,          \* BOOLEAN: api/mcp writers quiesced
    backupStep,              \* 0..TargetStep: step number for which unverified checkpoint exists (0 = none)
    backupSchema,            \* 0..TargetStep: schema revision stored in checkpoint
    mayHaveAdmittedWrites,   \* BOOLEAN: durable exposure fence persisted BEFORE starting containers
    liveWritesPossible,      \* BOOLEAN: runtime fact: containers started since last verified backup
    restoredAfterExposure    \* BOOLEAN: safety violation witness (must stay FALSE)

vars == <<lockHeld, jobStatus, stepIndex, lastVerified, liveImages, liveSchema,
          writersStopped, backupStep, backupSchema, mayHaveAdmittedWrites,
          liveWritesPossible, restoredAfterExposure>>

Statuses == {
    "idle", "pending", "preflight", "quiescing", "backing_up", "migrating",
    "starting", "verifying", "step_verified", "completed",
    "rolling_back", "rolled_back", "failed", "halted_operator_required"
}

TerminalStatuses == {"completed", "rolled_back", "failed", "halted_operator_required"}

Init ==
    /\ lockHeld = FALSE
    /\ jobStatus = "idle"
    /\ stepIndex = 0
    /\ lastVerified = 0
    /\ liveImages = 0
    /\ liveSchema = 0
    /\ writersStopped = FALSE
    /\ backupStep = 0
    /\ backupSchema = 0
    /\ mayHaveAdmittedWrites = FALSE
    /\ liveWritesPossible = FALSE
    /\ restoredAfterExposure = FALSE

\* Serialized admission under HostUpdaterLock (create_job)
AdmitJob ==
    /\ ~lockHeld
    /\ jobStatus = "idle"
    /\ jobStatus' = "pending"
    /\ stepIndex' = 0
    /\ mayHaveAdmittedWrites' = FALSE
    /\ liveWritesPossible' = FALSE
    /\ restoredAfterExposure' = FALSE
    /\ UNCHANGED <<lockHeld, lastVerified, liveImages, liveSchema, writersStopped, backupStep, backupSchema>>

\* Execution claims HostUpdaterLock on pending job (execute_job)
ClaimAndPreflight ==
    /\ ~lockHeld
    /\ jobStatus = "pending"
    /\ lockHeld' = TRUE
    /\ jobStatus' = "preflight"
    /\ UNCHANGED <<stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

PreflightFail ==
    /\ lockHeld
    /\ jobStatus = "preflight"
    /\ lockHeld' = FALSE
    /\ jobStatus' = "failed"
    /\ UNCHANGED <<stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

PreflightPass ==
    /\ lockHeld
    /\ jobStatus = "preflight"
    /\ stepIndex' = 1
    /\ jobStatus' = "quiescing"
    /\ UNCHANGED <<lockHeld, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

QuiesceDone ==
    /\ lockHeld
    /\ jobStatus = "quiescing"
    /\ writersStopped' = TRUE
    /\ jobStatus' = "backing_up"
    /\ UNCHANGED <<lockHeld, stepIndex, lastVerified, liveImages, liveSchema,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

\* Failure during quiescing/backing_up restarts verified stack WITHOUT restoring DB
BackupFailRecover ==
    /\ lockHeld
    /\ jobStatus \in {"quiescing", "backing_up"}
    /\ liveImages' = lastVerified
    /\ writersStopped' = FALSE
    /\ mayHaveAdmittedWrites' = TRUE
    /\ liveWritesPossible' = TRUE
    /\ lockHeld' = FALSE
    /\ jobStatus' = "failed"
    /\ UNCHANGED <<stepIndex, lastVerified, liveSchema, backupStep, backupSchema, restoredAfterExposure>>

BackupFailHalt ==
    /\ lockHeld
    /\ jobStatus \in {"quiescing", "backing_up"}
    /\ lockHeld' = FALSE
    /\ jobStatus' = "halted_operator_required"
    /\ UNCHANGED <<stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

\* Backup verified while writers are stopped: captures all earlier writes, resetting exposure flags
BackupVerified ==
    /\ lockHeld
    /\ jobStatus = "backing_up"
    /\ writersStopped
    /\ liveSchema = lastVerified
    /\ backupStep' = stepIndex
    /\ backupSchema' = liveSchema
    /\ mayHaveAdmittedWrites' = FALSE
    /\ liveWritesPossible' = FALSE
    /\ jobStatus' = "migrating"
    /\ UNCHANGED <<lockHeld, stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   restoredAfterExposure>>

\* Persists status="starting" AND mayHaveAdmittedWrites=TRUE BEFORE calling start_stack
MigrationSuccess ==
    /\ lockHeld
    /\ jobStatus = "migrating"
    /\ backupStep = stepIndex
    /\ backupSchema = lastVerified
    /\ liveSchema' = stepIndex
    /\ mayHaveAdmittedWrites' = TRUE
    /\ jobStatus' = "starting"
    /\ UNCHANGED <<lockHeld, stepIndex, lastVerified, liveImages, writersStopped,
                   backupStep, backupSchema, liveWritesPossible, restoredAfterExposure>>

\* Migration failed before starting containers (still pre-exposure)
MigrationFail ==
    /\ lockHeld
    /\ jobStatus = "migrating"
    /\ backupStep = stepIndex
    /\ jobStatus' = "rolling_back"
    /\ UNCHANGED <<lockHeld, stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

\* Compose `up -d` immediately publishes ports, so liveWritesPossible becomes TRUE
StackStarted ==
    /\ lockHeld
    /\ jobStatus = "starting"
    /\ liveImages' = stepIndex
    /\ writersStopped' = FALSE
    /\ liveWritesPossible' = TRUE
    /\ jobStatus' = "verifying"
    /\ UNCHANGED <<lockHeld, stepIndex, lastVerified, liveSchema,
                   backupStep, backupSchema, mayHaveAdmittedWrites, restoredAfterExposure>>

StartStackFail ==
    /\ lockHeld
    /\ jobStatus = "starting"
    /\ jobStatus' = "rolling_back"
    /\ UNCHANGED <<lockHeld, stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

VerifyPass ==
    /\ lockHeld
    /\ jobStatus = "verifying"
    /\ liveImages = stepIndex
    /\ liveSchema = stepIndex
    /\ lastVerified' = stepIndex
    /\ backupStep' = 0   \* Step checkpoint is now marked verified (not an unverified pre-image)
    /\ jobStatus' = "step_verified"
    /\ UNCHANGED <<lockHeld, stepIndex, liveImages, liveSchema, writersStopped,
                   backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

VerifyFail ==
    /\ lockHeld
    /\ jobStatus = "verifying"
    /\ jobStatus' = "rolling_back"
    /\ UNCHANGED <<lockHeld, stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

AdvanceNextStep ==
    /\ lockHeld
    /\ jobStatus = "step_verified"
    /\ stepIndex < TargetStep
    /\ stepIndex' = stepIndex + 1
    /\ jobStatus' = "quiescing"
    /\ UNCHANGED <<lockHeld, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

CompleteFinalize ==
    /\ lockHeld
    /\ jobStatus = "step_verified"
    /\ stepIndex = TargetStep
    /\ mayHaveAdmittedWrites
    /\ lockHeld' = FALSE
    /\ jobStatus' = "completed"
    /\ UNCHANGED <<stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

\* Rollback phase 1: automatic restore + persist exposure fence + start verified stack.
\* When GuardRestore = TRUE (production), only enabled while ~mayHaveAdmittedWrites.
\* When GuardRestore = FALSE (mutant), enabled after exposure and flips restoredAfterExposure!
RollbackRestoreAndStart ==
    /\ lockHeld
    /\ jobStatus = "rolling_back"
    /\ (GuardRestore => ~mayHaveAdmittedWrites)
    /\ backupStep = stepIndex
    /\ backupSchema = lastVerified
    /\ liveSchema' = backupSchema
    /\ liveImages' = lastVerified
    /\ writersStopped' = FALSE
    /\ restoredAfterExposure' = (restoredAfterExposure \/ liveWritesPossible \/ mayHaveAdmittedWrites)
    /\ mayHaveAdmittedWrites' = TRUE
    /\ liveWritesPossible' = TRUE
    /\ UNCHANGED <<lockHeld, jobStatus, stepIndex, lastVerified, backupStep, backupSchema>>

\* Rollback phase 2: finish terminal write after exposure marker was durably saved
RollbackFinish ==
    /\ lockHeld
    /\ jobStatus = "rolling_back"
    /\ mayHaveAdmittedWrites
    /\ liveImages = lastVerified
    /\ liveSchema = lastVerified
    /\ ~writersStopped
    /\ lockHeld' = FALSE
    /\ jobStatus' = "rolled_back"
    /\ UNCHANGED <<stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

\* Post-exposure failure or rollback failure: refuse auto-restore and halt for operator
RollbackHalt ==
    /\ lockHeld
    /\ jobStatus = "rolling_back"
    /\ lockHeld' = FALSE
    /\ jobStatus' = "halted_operator_required"
    /\ UNCHANGED <<stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

\* Crash & startup reconciliation actions (faithful to reconcile_on_startup)
CrashReconcilePreCutover ==
    /\ lockHeld
    /\ jobStatus \in {"preflight"}
    /\ lockHeld' = FALSE
    /\ jobStatus' = "failed"
    /\ UNCHANGED <<stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

CrashReconcileQuiesceOrBackup ==
    /\ lockHeld
    /\ jobStatus \in {"quiescing", "backing_up"}
    /\ liveImages' = lastVerified
    /\ writersStopped' = FALSE
    /\ mayHaveAdmittedWrites' = TRUE
    /\ liveWritesPossible' = TRUE
    /\ lockHeld' = FALSE
    /\ jobStatus' = "failed"
    /\ UNCHANGED <<stepIndex, lastVerified, liveSchema, backupStep, backupSchema, restoredAfterExposure>>

\* Crash after step_verified preserves milestone (NEVER restores pre-step-1 DB!)
CrashReconcileStepVerifiedIntermediate ==
    /\ lockHeld
    /\ jobStatus = "step_verified"
    /\ stepIndex < TargetStep
    /\ liveImages' = lastVerified
    /\ writersStopped' = FALSE
    /\ mayHaveAdmittedWrites' = TRUE
    /\ liveWritesPossible' = TRUE
    /\ lockHeld' = FALSE
    /\ jobStatus' = "failed"
    /\ UNCHANGED <<stepIndex, lastVerified, liveSchema, backupStep, backupSchema, restoredAfterExposure>>

CrashReconcileStepVerifiedFinal ==
    /\ lockHeld
    /\ jobStatus = "step_verified"
    /\ stepIndex = TargetStep
    /\ liveImages = TargetStep
    /\ liveSchema = TargetStep
    /\ mayHaveAdmittedWrites' = TRUE
    /\ lockHeld' = FALSE
    /\ jobStatus' = "completed"
    /\ UNCHANGED <<stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                   backupStep, backupSchema, liveWritesPossible, restoredAfterExposure>>

\* Crash mid-step during migrating/starting/verifying
CrashReconcileMidStep ==
    /\ lockHeld
    /\ jobStatus \in {"migrating", "starting", "verifying"}
    /\ IF jobStatus = "verifying" /\ stepIndex = TargetStep /\ liveImages = TargetStep /\ liveSchema = TargetStep THEN
           /\ lastVerified' = TargetStep
           /\ backupStep' = 0
           /\ mayHaveAdmittedWrites' = TRUE
           /\ lockHeld' = FALSE
           /\ jobStatus' = "completed"
           /\ UNCHANGED <<stepIndex, liveImages, liveSchema, writersStopped, backupSchema,
                          liveWritesPossible, restoredAfterExposure>>
       ELSE
           /\ jobStatus' = "rolling_back"
           /\ UNCHANGED <<lockHeld, stepIndex, lastVerified, liveImages, liveSchema, writersStopped,
                          backupStep, backupSchema, mayHaveAdmittedWrites, liveWritesPossible, restoredAfterExposure>>

TerminalStutter ==
    /\ jobStatus \in TerminalStatuses
    /\ UNCHANGED vars

Next ==
    \/ AdmitJob
    \/ ClaimAndPreflight
    \/ PreflightFail
    \/ PreflightPass
    \/ QuiesceDone
    \/ BackupFailRecover
    \/ BackupFailHalt
    \/ BackupVerified
    \/ MigrationSuccess
    \/ MigrationFail
    \/ StackStarted
    \/ StartStackFail
    \/ VerifyPass
    \/ VerifyFail
    \/ AdvanceNextStep
    \/ CompleteFinalize
    \/ RollbackRestoreAndStart
    \/ RollbackFinish
    \/ RollbackHalt
    \/ CrashReconcilePreCutover
    \/ CrashReconcileQuiesceOrBackup
    \/ CrashReconcileStepVerifiedIntermediate
    \/ CrashReconcileStepVerifiedFinal
    \/ CrashReconcileMidStep
    \/ TerminalStutter

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ lockHeld \in BOOLEAN
    /\ jobStatus \in Statuses
    /\ stepIndex \in 0..TargetStep
    /\ lastVerified \in 0..TargetStep
    /\ liveImages \in 0..TargetStep
    /\ liveSchema \in 0..TargetStep
    /\ writersStopped \in BOOLEAN
    /\ backupStep \in 0..TargetStep
    /\ backupSchema \in 0..TargetStep
    /\ mayHaveAdmittedWrites \in BOOLEAN
    /\ liveWritesPossible \in BOOLEAN
    /\ restoredAfterExposure \in BOOLEAN

BackupBeforeMigration ==
    (jobStatus = "migrating") =>
        (backupStep = stepIndex /\ backupSchema = lastVerified /\ writersStopped)

NoAutoRestoreAfterExposure ==
    ~restoredAfterExposure

StepMilestoneNeverRegressed ==
    (jobStatus = "failed" /\ lastVerified > 0) =>
        (liveSchema = lastVerified /\ liveImages = lastVerified)

CompletedConsistent ==
    (jobStatus = "completed") =>
        (liveImages = TargetStep /\ liveSchema = TargetStep /\ ~writersStopped /\ ~lockHeld)

RolledBackConsistent ==
    (jobStatus = "rolled_back") =>
        (liveImages = lastVerified /\ liveSchema = lastVerified /\ ~writersStopped /\ ~lockHeld)

LockReleasedOnTerminal ==
    (jobStatus \in TerminalStatuses) => ~lockHeld

=========================================================================
