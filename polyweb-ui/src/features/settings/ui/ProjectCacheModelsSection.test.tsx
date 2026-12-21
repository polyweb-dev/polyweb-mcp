import { act, render, renderHook, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, describe, expect, it, vi } from "vitest"
import type { ProjectCacheModelOverrides, ProjectCacheModelsResponse } from "@/domains/cache"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import { EMPTY_MODEL_SECRETS, reconcileDraftSecrets } from "../model/projectCacheModelsForm"
import { useProjectCacheModelsController } from "../model/useProjectCacheModelsController"
import { ProjectCacheModelsSection } from "./ProjectCacheModelsSection"

const PID = "00000000-0000-4000-8000-0000000000aa"
const MODELS_URL = `/api/v1/projects/${PID}/cache/models`
const PROBE_URL = `${MODELS_URL}/test-connection`
const BASE_CFG: ProjectCacheModelOverrides = {
  rerank_backend: "openai_compat", rerank_base_url: "https://api.a.example/v1", rerank_model: "m1",
  classifier_backend: "systemone_http", classifier_base_url: null, classifier_model: "openrouter/auto",
}
const FIXTURE: ProjectCacheModelsResponse = {
  project_id: PID, revision: 2, config: BASE_CFG,
  system_defaults: { rerank_backend: "none", rerank_base_url: null, rerank_model: null, classifier_backend: "heuristic", classifier_base_url: null, classifier_model: null },
  secrets: { rerank_configured: true, classifier_configured: false },
}

describe("ProjectCacheModelsSection transitional coverage", () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

  it("reconciles draft secrets across endpoint origins, default URLs, invalid URLs, and disabled slots", () => {
    const secrets = { values: { rerank: "sk-r", classifier: "sk-c" }, clear: { rerank: true, classifier: true } }
    expect(reconcileDraftSecrets(BASE_CFG, { ...BASE_CFG, rerank_backend: "none", classifier_backend: "heuristic" }, secrets)).toEqual(EMPTY_MODEL_SECRETS)
    expect(reconcileDraftSecrets(BASE_CFG, { ...BASE_CFG, rerank_base_url: "https://api.b.example/v1", classifier_base_url: "https://openrouter.ai" }, secrets)).toEqual({
      values: { rerank: "", classifier: "sk-c" }, clear: { rerank: false, classifier: true },
    })
    expect(reconcileDraftSecrets({ ...BASE_CFG, rerank_base_url: "ftp://bad" }, { ...BASE_CFG, rerank_base_url: "not-a-url" }, secrets).values.rerank).toBe("sk-r")
    expect(reconcileDraftSecrets(BASE_CFG, { ...BASE_CFG, rerank_backend: "cohere_v2" }, secrets).values.rerank).toBe("")
  })

  it("renders load-error recovery and exercises controller probe, save, conflict, discard, and reload", async () => {
    let gets = 0
    let putMode: "ok" | "conflict" = "ok"
    const stub = installFetchStub((req) => {
      if (req.url === PROBE_URL) {
        return ok({
          ok: true, target: "rerank", latency_ms: 12, detail: "ok", error: null,
          tested_at: "2026-01-01T00:00:00Z", dimension_mismatch: false,
          detected_dimensions: null, configured_dimensions: null,
        })
      }
      if (req.url === MODELS_URL && req.method === "PUT") {
        return putMode === "conflict" ? err(409, { detail: "conflict" }) : ok({ ...FIXTURE, revision: 3 })
      }
      return ++gets === 1 ? err(500, { detail: "down" }) : ok(FIXTURE)
    })

    render(<ProjectCacheModelsSection accountId="acc" projectId={PID} canManageKeys canWrite settingsRevision={2} onSaved={vi.fn()} />)
    expect(await screen.findByText(/Could not load model override settings/i)).toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByText("Settings loaded.")).toBeInTheDocument()

    const { result, rerender } = renderHook(
      ({ rev }: { rev: number }) => useProjectCacheModelsController({ accountId: "acc", projectId: PID, canManageKeys: true, settingsRevision: rev, onSaved: vi.fn() }),
      { initialProps: { rev: 2 } },
    )
    await waitFor(() => expect(result.current.loaded?.revision).toBe(2))
    act(() => result.current.patchConfig({ rerank_base_url: "bad-url" }))
    act(() => result.current.save())
    expect(result.current.error).toBeTruthy()
    act(() => result.current.patchConfig({ rerank_base_url: "https://api.a.example/v1", rerank_model: "m2" }))
    act(() => result.current.updateSecret("rerank", { value: "sk-1" }))
    act(() => result.current.testConnection("rerank"))
    await waitFor(() => expect(result.current.probes.rerank?.status).toBe("done"))
    act(() => result.current.save())
    await waitFor(() => expect(result.current.loaded?.revision).toBe(3))

    putMode = "conflict"
    act(() => result.current.patchConfig({ rerank_model: "m3" }))
    act(() => result.current.save())
    await waitFor(() => expect(result.current.conflict).toBe(true))
    act(() => result.current.discard())
    expect(result.current.conflict).toBe(false)
    const getsBeforeReload = stub.requests.filter((r) => r.method === "GET").length
    act(() => result.current.reload())
    await waitFor(() => expect(stub.requests.filter((r) => r.method === "GET").length).toBeGreaterThan(getsBeforeReload))
    rerender({ rev: 5 })
    await waitFor(() => expect(stub.requests.filter((r) => r.method === "GET").length).toBeGreaterThan(getsBeforeReload + 1))
  })
})
