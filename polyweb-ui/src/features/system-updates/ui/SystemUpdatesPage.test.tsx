import { act, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import type { StartUpdateResponse, SystemUpdatePlanResponse, UpdateJobRecord } from "@/domains/release"
import { installFetchStub, ok } from "@/test/fetchMock"
import { SystemUpdatesPage } from "./SystemUpdatesPage"

const PLAN_RESPONSE: SystemUpdatePlanResponse = {
  installed: {
    version: "0.1.0",
    git_sha: "9d11d3c00000",
    channel: "beta",
    built_at: "2026-12-08T10:00:00Z",
    alembic_head: "0009_usage_event_cost",
    docs_url: "https://docs.polyweb.dev/beta/",
    release_notes_url: "https://docs.polyweb.dev/releases/v0-1-0/",
  },
  channel: "beta",
  updater_configured: true,
  available_version: "0.2.0",
  plan: {
    installed: {
      version: "0.1.0",
      channel: "beta",
      backend_digest: "ghcr.io/polyweb-dev/polyweb-backend@sha256:" + "a".repeat(64),
      ui_digest: "ghcr.io/polyweb-dev/polyweb-ui@sha256:" + "b".repeat(64),
      alembic_revision: "0009_usage_event_cost",
      git_sha: "9d11d3c00000",
    },
    target_version: "0.2.0",
    channel: "beta",
    total_estimated_downtime_seconds: 45,
    requires_backup_restore_only: false,
    notes: ["Resolved 2 ordered upgrade step(s): 0.1.0 -> 0.1.1 -> 0.2.0"],
    steps: [
      {
        from_version: "0.1.0",
        to_version: "0.1.1",
        backend_image: "ghcr.io/polyweb-dev/polyweb-backend@sha256:" + "c".repeat(64),
        ui_image: "ghcr.io/polyweb-dev/polyweb-ui@sha256:" + "d".repeat(64),
        expected_alembic_revision: "0010_step_one",
        requires_migration: true,
        breaking_changes: false,
        estimated_downtime_seconds: 20,
        release_notes_url: "https://docs.polyweb.dev/releases/v0-1-1/",
        docs_url: "https://docs.polyweb.dev/beta/",
      },
      {
        from_version: "0.1.1",
        to_version: "0.2.0",
        backend_image: "ghcr.io/polyweb-dev/polyweb-backend@sha256:" + "e".repeat(64),
        ui_image: "ghcr.io/polyweb-dev/polyweb-ui@sha256:" + "f".repeat(64),
        expected_alembic_revision: "0011_step_two",
        requires_migration: true,
        breaking_changes: true,
        estimated_downtime_seconds: 25,
        release_notes_url: "https://docs.polyweb.dev/releases/v0-2-0/",
        docs_url: "https://docs.polyweb.dev/beta/",
      },
    ],
  },
  active_job: null,
  status_message: null,
}

const STARTED_RESPONSE: StartUpdateResponse = {
  job_id: "upd-abc123",
  status: "pending",
  progress_token: "tok-secret-progress",
  progress_url: "/_updater/jobs/upd-abc123",
  target_version: "0.2.0",
  steps: PLAN_RESPONSE.plan!.steps,
}

const COMPLETED_JOB: UpdateJobRecord = {
  job_id: "upd-abc123",
  idempotency_key: "key-1",
  requested_by: "admin-1",
  channel: "beta",
  target_version: "0.2.0",
  status: "completed",
  created_at: "2026-12-08T10:00:00Z",
  updated_at: "2026-12-08T10:01:00Z",
  may_have_admitted_writes: true,
  halt_cleared_at: null,
  current_step_index: 1,
  last_verified_version: "0.2.0",
  last_verified_backend_image: PLAN_RESPONSE.plan!.steps[1]!.backend_image,
  last_verified_ui_image: PLAN_RESPONSE.plan!.steps[1]!.ui_image,
  last_verified_schema: "0011_step_two",
  steps: PLAN_RESPONSE.plan!.steps,
  events: ["[2026-12-08T10:01:00Z] Upgrade completed cleanly at 0.2.0"],
  error: null,
}

describe("SystemUpdatesPage", () => {
  beforeEach(() => {
    window.sessionStorage.clear()
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("shows ordered stops, confirms upgrade, and polls protected updater progress directly", async () => {
    const progressAuthHeaders: string[] = []
    let pollCount = 0
    installFetchStub((req) => {
      if (req.url === "/api/v1/system/updates/plan") return ok(PLAN_RESPONSE)
      if (req.url === "/api/v1/system/updates" && req.method === "POST") return ok(STARTED_RESPONSE, 202)
      if (req.url.startsWith("/_updater/jobs/upd-abc123")) {
        progressAuthHeaders.push(req.headers.authorization ?? req.headers.Authorization ?? "")
        pollCount += 1
        if (pollCount === 1) {
          return ok({ ...COMPLETED_JOB, status: "migrating", events: ["Migrating step 1"] })
        }
        return ok(COMPLETED_JOB)
      }
      return ok({}, 404)
    })

    const user = userEvent.setup()
    render(<SystemUpdatesPage />)

    expect(await screen.findByText(/Upgrade path to/i)).toBeInTheDocument()
    expect(screen.getByText(/Breaking changes/i)).toBeInTheDocument()
    expect(screen.getByText(/0010_step_one/i)).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: /Update to v0\.2\.0/i }))
    await user.click(screen.getByRole("button", { name: /Confirm update to v0\.2\.0/i }))

    const progressLink = await screen.findByRole("link", { name: /Open standalone progress page/i })
    expect(progressLink).toHaveAttribute(
      "href",
      "/_updater/jobs/upd-abc123?token=tok-secret-progress"
    )
    expect(progressAuthHeaders).toContain("Bearer tok-secret-progress")
  })

  it("renders unconfigured, up-to-date, backup-restore-only, and error states cleanly", async () => {
    let mode: "error" | "unconfigured" | "up_to_date" | "restore_only" = "error"
    installFetchStub((req) => {
      if (req.url === "/api/v1/system/updates/plan") {
        if (mode === "error") return ok({ detail: "updater unreachable" }, 503)
        if (mode === "unconfigured") {
          return ok({ ...PLAN_RESPONSE, updater_configured: false, plan: null })
        }
        if (mode === "up_to_date") {
          return ok({ ...PLAN_RESPONSE, plan: { ...PLAN_RESPONSE.plan!, steps: [] } })
        }
        return ok({
          ...PLAN_RESPONSE,
          plan: {
            ...PLAN_RESPONSE.plan!,
            requires_backup_restore_only: true,
            notes: ["Use backup restore."],
          },
        })
      }
      return ok({}, 404)
    })

    const user = userEvent.setup()
    render(<SystemUpdatesPage />)
    expect(await screen.findByRole("alert")).toHaveTextContent(/updater unreachable/i)

    mode = "unconfigured"
    await user.click(screen.getByRole("button", { name: /Check for updates/i }))
    expect(await screen.findByText(/Host updater not connected/i)).toBeInTheDocument()

    mode = "up_to_date"
    await user.click(screen.getByRole("button", { name: /Check for updates/i }))
    expect(await screen.findByText(/is up to date on the/i)).toBeInTheDocument()

    mode = "restore_only"
    await user.click(screen.getByRole("button", { name: /Check for updates/i }))
    expect(await screen.findByText(/Backup restore required/i)).toBeInTheDocument()
  })

  it("hides Update button while a server-reported job is active and polls plan updates", async () => {
    vi.useFakeTimers()
    try {
      let planCalls = 0
      installFetchStub((req) => {
        if (req.url === "/api/v1/system/updates/plan") {
          planCalls += 1
          if (planCalls === 1) {
            return ok({
              ...PLAN_RESPONSE,
              active_job: { ...COMPLETED_JOB, status: "migrating", events: ["Migrating step 1"] },
            })
          }
          return ok({
            ...PLAN_RESPONSE,
            installed: { ...PLAN_RESPONSE.installed, version: "0.2.0" },
            plan: { ...PLAN_RESPONSE.plan!, steps: [] },
            active_job: COMPLETED_JOB,
          })
        }
        return ok({}, 404)
      })

      render(<SystemUpdatesPage />)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0)
      })

      expect(screen.getByText("Update in progress")).toBeInTheDocument()
      expect(screen.queryByRole("button", { name: /Update to v0\.2\.0/i })).not.toBeInTheDocument()

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2500)
      })
      expect(planCalls).toBeGreaterThanOrEqual(2)
      expect(screen.getByText(/is up to date on the/i)).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  it("refreshes the upgrade plan when a polled updater job reaches a terminal status", async () => {
    let planCalls = 0
    installFetchStub((req) => {
      if (req.url === "/api/v1/system/updates/plan") {
        planCalls += 1
        if (planCalls === 1) return ok(PLAN_RESPONSE)
        return ok({
          ...PLAN_RESPONSE,
          installed: { ...PLAN_RESPONSE.installed, version: "0.2.0" },
          plan: { ...PLAN_RESPONSE.plan!, steps: [] },
          active_job: COMPLETED_JOB,
        })
      }
      if (req.url === "/api/v1/system/updates" && req.method === "POST") return ok(STARTED_RESPONSE, 202)
      if (req.url.startsWith("/_updater/jobs/upd-abc123")) return ok(COMPLETED_JOB)
      return ok({}, 404)
    })

    const user = userEvent.setup()
    render(<SystemUpdatesPage />)
    expect(await screen.findByRole("button", { name: /Update to v0\.2\.0/i })).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: /Update to v0\.2\.0/i }))
    await user.click(screen.getByRole("button", { name: /Confirm update to v0\.2\.0/i }))

    expect(await screen.findByText(/is up to date on the/i)).toBeInTheDocument()
    expect(planCalls).toBeGreaterThanOrEqual(2)
  })
})
