import { useState } from "react"
import { ArrowRight, ArrowUpCircle, CheckCircle2, ExternalLink, ShieldAlert } from "lucide-react"
import type { SystemUpdatePlanResponse, UpgradePlan } from "@/domains/release"
import { Button } from "@/shared/ui/button"

export interface UpdatePlanCardProps {
  readonly data: SystemUpdatePlanResponse
  readonly starting: boolean
  readonly jobActive: boolean
  readonly startError: string | null
  readonly onStart: () => void
}

function renderStepList(plan: UpgradePlan) {
  return (
    <ol className="mt-4 space-y-2.5">
      {plan.steps.map((step) => (
        <li
          key={`${step.from_version}-${step.to_version}`}
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border-subtle)] bg-[var(--surface)] px-3.5 py-2.5 text-[13px]"
        >
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-mono text-[var(--muted)]">v{step.from_version}</span>
            <ArrowRight aria-hidden="true" className="size-3.5 text-[var(--muted)]" />
            <span className="font-mono font-semibold text-[var(--text-strong)]">
              v{step.to_version}
            </span>
            {step.requires_migration && (
              <span className="rounded bg-[var(--raised)] px-2 py-0.5 text-[11px] font-medium text-[var(--text-strong)]">
                DB migration → {step.expected_alembic_revision}
              </span>
            )}
            {step.breaking_changes && (
              <span className="inline-flex items-center gap-1 rounded bg-[var(--status-danger)]/15 px-2 py-0.5 text-[11px] font-medium text-[var(--status-danger)]">
                <ShieldAlert aria-hidden="true" className="size-3" />
                Breaking changes
              </span>
            )}
          </div>
          <div className="flex items-center gap-3 text-[12px] text-[var(--muted)]">
            <span>~{step.estimated_downtime_seconds}s downtime</span>
            <a
              href={step.release_notes_url}
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 text-[var(--signal)] hover:underline"
            >
              Release notes
              <ExternalLink aria-hidden="true" className="size-3" />
            </a>
          </div>
        </li>
      ))}
    </ol>
  )
}

function renderActionControls(
  plan: UpgradePlan,
  confirming: boolean,
  handlers: {
    readonly setConfirming: (next: boolean) => void
    readonly starting: boolean
    readonly jobActive: boolean
    readonly onStart: () => void
  }
) {
  if (handlers.jobActive) {
    return (
      <span
        role="status"
        className="inline-flex items-center gap-1.5 rounded-md border border-[var(--border-subtle)] bg-[var(--surface)] px-3 py-1.5 text-[12px] font-medium text-[var(--muted)]"
      >
        Update in progress
      </span>
    )
  }
  if (!confirming) {
    return (
      <Button
        type="button"
        onClick={() => handlers.setConfirming(true)}
        disabled={handlers.starting}
        className="gap-1.5"
      >
        <ArrowUpCircle aria-hidden="true" className="size-4" />
        Update to v{plan.target_version}
      </Button>
    )
  }
  const hasBreaking = plan.steps.some((step) => step.breaking_changes)
  return (
    <div className="flex flex-wrap items-center gap-2">
      {hasBreaking && (
        <span className="text-[12px] text-[var(--status-danger)]">
          Includes breaking changes · ~{plan.total_estimated_downtime_seconds}s downtime
        </span>
      )}
      <Button type="button" variant="ghost" onClick={() => handlers.setConfirming(false)}>
        Cancel
      </Button>
      <Button type="button" onClick={handlers.onStart} disabled={handlers.starting}>
        {handlers.starting ? "Starting upgrade…" : `Confirm update to v${plan.target_version}`}
      </Button>
    </div>
  )
}

export function UpdatePlanCard({
  data,
  starting,
  jobActive,
  startError,
  onStart,
}: UpdatePlanCardProps) {
  const [confirming, setConfirming] = useState(false)

  if (!data.updater_configured) {
    return (
      <section className="rounded-xl border border-[var(--border-subtle)] bg-[var(--elevated)] p-5 text-[13px] text-[var(--muted)]">
        <p className="font-medium text-[var(--text-strong)]">Host updater not connected</p>
        <p className="mt-1">
          {data.status_message ?? (
            <>
              Configure <code className="font-mono text-[var(--text-strong)]">POLYWEB_UPDATER_URL</code> and{" "}
              <code className="font-mono text-[var(--text-strong)]">POLYWEB_UPDATER_HMAC_SECRET</code> on the host to
              enable one-click verified upgrades.
            </>
          )}
        </p>
      </section>
    )
  }

  const { plan } = data
  if (plan === null) {
    return (
      <section className="rounded-xl border border-[var(--border-subtle)] bg-[var(--elevated)] p-5 text-[13px] text-[var(--muted)]">
        {data.status_message ?? "No upgrade plan is currently available from the host updater."}
      </section>
    )
  }

  if (plan.requires_backup_restore_only) {
    return (
      <section className="rounded-xl border border-[var(--status-danger)]/40 bg-[var(--elevated)] p-5 text-[13px]">
        <p className="font-semibold text-[var(--status-danger)]">Backup restore required</p>
        <p className="mt-1 text-[var(--muted)]">{plan.notes.join(" ")}</p>
      </section>
    )
  }

  if (plan.steps.length === 0) {
    return (
      <section className="flex items-center gap-2.5 rounded-xl border border-[var(--border-subtle)] bg-[var(--elevated)] p-5 text-[13px] text-[var(--text-strong)]">
        <CheckCircle2 aria-hidden="true" className="size-4 text-emerald-500" />
        <span>
          Polyweb <span className="font-mono">v{data.installed.version}</span> is up to date on the{" "}
          <span className="font-mono">{data.channel}</span> channel.
        </span>
      </section>
    )
  }

  return (
    <section className="rounded-xl border border-[var(--border-subtle)] bg-[var(--elevated)] p-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h3 className="text-[15px] font-semibold text-[var(--text-strong)]">
            Upgrade path to <span className="font-mono">v{plan.target_version}</span>
          </h3>
          <p className="mt-1 text-[13px] text-[var(--muted)]">
            {plan.steps.length} verified stop{plan.steps.length === 1 ? "" : "s"} · estimated total
            downtime ~{plan.total_estimated_downtime_seconds}s
          </p>
        </div>

        {renderActionControls(plan, confirming, {
          setConfirming,
          starting,
          jobActive,
          onStart: () => {
            setConfirming(false)
            onStart()
          },
        })}
      </div>

      {startError && (
        <p role="alert" className="mt-3 text-[13px] text-[var(--status-danger)]">
          {startError}
        </p>
      )}
      {renderStepList(plan)}
    </section>
  )
}
