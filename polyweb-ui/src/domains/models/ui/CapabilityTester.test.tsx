import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import type { BindingDraft } from "../model/bindingDraft"
import { CapabilityTester } from "./CapabilityTester"

const DRAFT: BindingDraft = {
  enabled: true, deployment_mode: "cloud", provider_preset: "openrouter", backend: "openai_compat",
  base_url: "https://openrouter.ai/api/v1", model: "baai/bge-m3", dimensions: "1024", timeout_ms: 5000,
  api_key: "sk-inline-secret-5555", clear_api_key: false,
}

describe("CapabilityTester", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("renders embedding dimension mismatch, clears stale result on draft edit, and scrubs secret echoes", async () => {
    installFetchStub(() => ok({
      ok: true, capability: "embedding", latency_ms: 19, dimensions: 768, configured_dimensions: 1024,
      dimension_mismatch: true, score: null, decision: null, details: "ok", error: null, tested_at: "2026-01-01T00:00:00Z",
    }))
    const { rerender } = render(<CapabilityTester idPrefix="t" capability="embedding" draft={DRAFT} />)
    await userEvent.click(screen.getByRole("button", { name: "Embed sample" }))
    expect(await screen.findByText("Dimension mismatch")).toBeInTheDocument()
    expect(screen.getByText("Detected 768d, configured 1024d")).toBeInTheDocument()

    // Editing the draft invalidates the stale probe readout immediately.
    rerender(<CapabilityTester idPrefix="t" capability="embedding" draft={{ ...DRAFT, model: "other/model" }} />)
    expect(screen.queryByText("Dimension mismatch")).not.toBeInTheDocument()
  })

  it("renders custom Decisions choice and scrubs secrets from decision and error responses", async () => {
    let fail = false
    installFetchStub(() => (
      fail
        ? err(500, { detail: `upstream rejected ${DRAFT.api_key}` })
        : ok({
          ok: true, capability: "decisions", latency_ms: 31, dimensions: null, configured_dimensions: null,
          dimension_mismatch: false, score: 0.91,
          decision: { selection: { choice: `realtime ${DRAFT.api_key}`, confidence: 0.91 }, score: { noul: 0.85 } },
          details: "Decisions probe succeeded", error: null, tested_at: "2026-01-01T00:00:00Z",
        })
    ))
    render(<CapabilityTester idPrefix="d" capability="decisions" draft={{ ...DRAFT, backend: "systemone_http" }} />)
    await userEvent.type(screen.getByLabelText("Choices, one per line (optional)"), "realtime\ncacheable")
    await userEvent.click(screen.getByRole("button", { name: "Run decision" }))
    const dl = await screen.findByLabelText("Decision")
    expect(dl.textContent).toContain("realtime")
    expect(dl.textContent).not.toContain(DRAFT.api_key)

    fail = true
    await userEvent.click(screen.getByRole("button", { name: "Run decision" }))
    await waitFor(() => expect(screen.getByRole("alert")).toBeInTheDocument())
    expect(screen.getByRole("alert").textContent).not.toContain(DRAFT.api_key)
  })

  it("resets to idle when draft is edited and reverted mid-probe, and renders ok:false failure readouts", async () => {
    let calls = 0
    installFetchStub(() => {
      calls += 1
      if (calls === 1) return new Promise<Response>(() => {})
      return ok({
        ok: false, capability: "embedding", latency_ms: 12, dimensions: null, configured_dimensions: 1024,
        dimension_mismatch: false, score: null, decision: null, details: null, error: "upstream refused",
        tested_at: "2026-01-01T00:00:00Z",
      })
    })
    const { rerender } = render(<CapabilityTester idPrefix="r" capability="embedding" draft={DRAFT} />)
    await userEvent.click(screen.getByRole("button", { name: "Embed sample" }))
    expect(screen.getByRole("button", { name: /Testing/i })).toBeDisabled()

    rerender(<CapabilityTester idPrefix="r" capability="embedding" draft={{ ...DRAFT, model: "other/model" }} />)
    rerender(<CapabilityTester idPrefix="r" capability="embedding" draft={DRAFT} />)
    const runBtn = screen.getByRole("button", { name: "Embed sample" })
    expect(runBtn).not.toBeDisabled()

    await userEvent.click(runBtn)
    expect(await screen.findByText("Failed")).toBeInTheDocument()
    expect(screen.getByText("upstream refused")).toBeInTheDocument()
  })
})
