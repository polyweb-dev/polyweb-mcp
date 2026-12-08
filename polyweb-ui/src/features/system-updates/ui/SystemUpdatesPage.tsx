import { ExternalLink, RefreshCw } from "lucide-react"
import type { UpdateJobRecord } from "@/domains/release"
import { Button } from "@/shared/ui/button"
import { isTerminalJobStatus, useSystemUpdates } from "../model/useSystemUpdates"
import { UpdatePlanCard } from "./UpdatePlanCard"

function renderProgressCard(
  job: UpdateJobRecord,
  standaloneUrl: string | null,
  pollError: string | null
) {
  const terminal = isTerminalJobStatus(job.status)
  return (
    <section
      aria-label="Update progress"
      className="rounded-xl border border-[var(--border-subtle)] bg-[var(--elevated)] p-5"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="text-[15px] font-semibold text-[var(--text-strong)]">
            Update job <span className="font-mono">{job.job_id}</span>
          </h2>
          <p className="mt-0.5 text-[13px] text-[var(--muted)]">
            Status: <span className="font-mono text-[var(--text-strong)]">{job.status}</span> ·
            Last verified: <span className="font-mono">v{job.last_verified_version}</span> (schema{" "}
            <span className="font-mono">{job.last_verified_schema}</span>)
          </p>
        </div>
        {standaloneUrl && !terminal && (
          <a
            href={standaloneUrl}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1.5 rounded-md border border-[var(--border-subtle)] px-3 py-1.5 text-[12px] font-medium text-[var(--text-strong)] hover:bg-[var(--raised)]"
          >
            Open standalone progress page
            <ExternalLink aria-hidden="true" className="size-3.5" />
          </a>
        )}
      </div>

      {pollError && (
        <p role="status" className="mt-3 text-[12px] text-[var(--muted)]">
          {pollError}
        </p>
      )}
      {job.error && (
        <p role="alert" className="mt-3 text-[13px] text-[var(--status-danger)]">
          {job.error}
        </p>
      )}
      <ul className="mt-4 max-h-60 space-y-1 overflow-y-auto rounded-lg bg-[var(--surface)] p-3 font-mono text-[12px] text-[var(--muted)]">
        {job.events.map((line, idx) => (
          <li key={`${idx}-${line}`}>{line}</li>
        ))}
      </ul>
    </section>
  )
}

/** System administrator screen for reviewing release plans and driving host upgrades. */
export function SystemUpdatesPage() {
  const { state, starting, startError, session, liveJob, pollError, reload, triggerUpdate } =
    useSystemUpdates()

  const standaloneUrl =
    session !== null
      ? `${session.progressUrl}?token=${encodeURIComponent(session.progressToken)}`
      : null
  const displayedJob = liveJob ?? (state.kind === "ready" ? state.data.active_job : null)

  return (
    <div className="mx-auto flex w-full max-w-4xl flex-col gap-6">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-[20px] font-semibold tracking-tight text-[var(--text-strong)]">
            System updates
          </h1>
          <p className="mt-1 text-[13px] text-[var(--muted)]">
            Verify release signatures, review ordered migration stops, and trigger digest-pinned
            host upgrades.
          </p>
        </div>
        <Button type="button" variant="ghost" onClick={reload} className="gap-1.5">
          <RefreshCw aria-hidden="true" className="size-4" />
          Check for updates
        </Button>
      </header>

      {state.kind === "loading" && (
        <p className="text-[13px] text-[var(--muted)]">
          Checking installed version and release catalog…
        </p>
      )}

      {state.kind === "error" && (
        <p
          role="alert"
          className="rounded-lg border border-[var(--status-danger)]/40 p-4 text-[13px] text-[var(--status-danger)]"
        >
          {state.message}
        </p>
      )}

      {state.kind === "ready" && (
        <>
          <section className="grid gap-4 rounded-xl border border-[var(--border-subtle)] bg-[var(--elevated)] p-5 sm:grid-cols-3">
            <div>
              <p className="text-[12px] text-[var(--muted)]">Installed version</p>
              <p className="mt-1 font-mono text-[15px] font-semibold text-[var(--text-strong)]">
                v{state.data.installed.version}
              </p>
              <p className="mt-0.5 font-mono text-[12px] text-[var(--muted)]">
                {state.data.installed.git_sha.slice(0, 12)}
              </p>
            </div>
            <div>
              <p className="text-[12px] text-[var(--muted)]">Channel &amp; schema</p>
              <p className="mt-1 font-mono text-[14px] text-[var(--text-strong)]">
                {state.data.channel}
              </p>
              <p className="mt-0.5 font-mono text-[12px] text-[var(--muted)]">
                {state.data.installed.alembic_head || "unknown"}
              </p>
            </div>
            <div>
              <p className="text-[12px] text-[var(--muted)]">Documentation</p>
              <div className="mt-1 flex flex-col gap-1 text-[13px]">
                <a
                  href={state.data.installed.docs_url}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1 text-[var(--signal)] hover:underline"
                >
                  Matching guide set
                  <ExternalLink aria-hidden="true" className="size-3" />
                </a>
                <a
                  href={state.data.installed.release_notes_url}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-flex items-center gap-1 text-[var(--muted)] hover:text-[var(--text-strong)] hover:underline"
                >
                  Release notes
                  <ExternalLink aria-hidden="true" className="size-3" />
                </a>
              </div>
            </div>
          </section>

          <UpdatePlanCard
            data={state.data}
            starting={starting}
            startError={startError}
            onStart={() => {
              const plan = state.data.plan
              if (!plan) return
              void triggerUpdate(plan.target_version, plan.channel)
            }}
          />

          {displayedJob !== null && renderProgressCard(displayedJob, standaloneUrl, pollError)}
        </>
      )}
    </div>
  )
}
