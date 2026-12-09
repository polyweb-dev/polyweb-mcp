export type ReleaseChannel = "stable" | "beta" | "nightly" | "dev"
export type PublishedChannel = "stable" | "beta" | "nightly"

export interface EmbeddedBuildInfo {
  readonly version: string
  readonly git_sha: string
  readonly channel: ReleaseChannel
  readonly built_at: string
}

export interface BuildInfo extends EmbeddedBuildInfo {
  readonly alembic_head: string
  readonly docs_url: string
  readonly release_notes_url: string
}

export interface UpgradeStep {
  readonly from_version: string
  readonly to_version: string
  readonly backend_image: string
  readonly ui_image: string
  readonly expected_alembic_revision: string
  readonly requires_migration: boolean
  readonly breaking_changes: boolean
  readonly estimated_downtime_seconds: number
  readonly release_notes_url: string
  readonly docs_url: string
}

export interface InstalledState {
  readonly version: string
  readonly channel: ReleaseChannel
  readonly backend_digest: string
  readonly ui_digest: string
  readonly alembic_revision: string
  readonly git_sha: string
}

export interface UpgradePlan {
  readonly installed: InstalledState
  readonly target_version: string
  readonly channel: PublishedChannel
  readonly steps: readonly UpgradeStep[]
  readonly total_estimated_downtime_seconds: number
  readonly requires_backup_restore_only: boolean
  readonly notes: readonly string[]
}

export type JobStatus =
  | "pending"
  | "preflight"
  | "quiescing"
  | "backing_up"
  | "migrating"
  | "starting"
  | "verifying"
  | "step_verified"
  | "completed"
  | "rolling_back"
  | "rolled_back"
  | "failed"
  | "halted_operator_required"

export interface UpdateJobRecord {
  readonly job_id: string
  readonly idempotency_key: string
  readonly requested_by: string
  readonly channel: PublishedChannel
  readonly target_version: string
  readonly status: JobStatus
  readonly created_at: string
  readonly updated_at: string
  readonly may_have_admitted_writes: boolean
  readonly halt_cleared_at: string | null
  readonly current_step_index: number
  readonly last_verified_version: string
  readonly last_verified_backend_image: string
  readonly last_verified_ui_image: string
  readonly last_verified_schema: string
  readonly steps: readonly UpgradeStep[]
  readonly events: readonly string[]
  readonly error: string | null
}

export interface StartUpdateResponse {
  readonly job_id: string
  readonly status: JobStatus
  readonly progress_token: string | null
  readonly progress_url: string
  readonly target_version: string
  readonly steps: readonly UpgradeStep[]
}

export interface SystemUpdatePlanResponse {
  readonly installed: BuildInfo
  readonly channel: ReleaseChannel
  readonly updater_configured: boolean
  readonly available_version: string | null
  readonly plan: UpgradePlan | null
  readonly active_job: UpdateJobRecord | null
  readonly status_message: string | null
}
