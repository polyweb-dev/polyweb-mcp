import { afterEach, describe, expect, it, vi } from "vitest"
import { renderHook, waitFor } from "@testing-library/react"
import { installFetchStub, ok, type RecordedRequest } from "@/test/fetchMock"
import { PRESETS_FIXTURE, discoveryFixture } from "@/test/modelsFixtures"
import type { BindingDraft } from "./bindingDraft"
import type { ModelProviderPreset } from "./modelsTypes"
import { useModelDiscovery } from "./useModelDiscovery"

const SETTLE_MS = 450
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))
const presetById = (id: string): ModelProviderPreset => {
  const preset = PRESETS_FIXTURE.find((p) => p.id === id)
  if (!preset) throw new Error(`missing preset ${id}`)
  return preset
}
const draftOf = (over: Partial<BindingDraft>): BindingDraft => ({
  enabled: true, deployment_mode: "custom", provider_preset: "custom", backend: "openai_compat", base_url: "", model: "", dimensions: "",
  timeout_ms: 5000, api_key: "", clear_api_key: false, ...over,
})
const discoverCalls = (stub: { requests: RecordedRequest[] }) => stub.requests.filter((r) => r.url === "/api/v1/system/models/discover")

function renderDiscovery(draft: BindingDraft, preset: ModelProviderPreset) {
  return renderHook((props: { draft: BindingDraft }) => useModelDiscovery({ capability: "rerank", draft: props.draft, preset }), { initialProps: { draft } })
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("useModelDiscovery", () => {
  it("waits for an endpoint URL on a provider without a default, instead of discovering with no URL", async () => {
    const stub = installFetchStub(() => ok(discoveryFixture([])))
    const { result } = renderDiscovery(draftOf({}), presetById("custom"))

    expect(result.current.state).toEqual({ status: "idle", reason: "endpoint" })
    await sleep(SETTLE_MS)
    expect(discoverCalls(stub)).toHaveLength(0)
  })

  it("fires exactly one debounced request when the gate opens while the URL is still being typed", async () => {
    const stub = installFetchStub(() => ok(discoveryFixture([], { capability: "rerank", provider_preset: "custom" })))
    const { result, rerender } = renderDiscovery(draftOf({}), presetById("custom"))

    for (const url of ["h", "http://", "http://tei", "http://tei.internal", "http://tei.internal:8080"]) rerender({ draft: draftOf({ base_url: url }) })
    expect(result.current.state).toEqual({ status: "loading" })
    expect(discoverCalls(stub)).toHaveLength(0)

    await waitFor(() => expect(result.current.state.status).toBe("ready"))
    await sleep(SETTLE_MS)
    expect(discoverCalls(stub)).toHaveLength(1)
    expect(discoverCalls(stub)[0]?.body).toEqual({ capability: "rerank", provider_preset: "custom", deployment_mode: "custom", base_url: "http://tei.internal:8080" })
  })

  it("re-discovers once a pasted key settles, and scrubs that key from the server's error", async () => {
    const SECRET = "co-live/secret+key"
    const stub = installFetchStub((req) => {
      const key = (req.body as { api_key?: string }).api_key
      return ok(discoveryFixture([], key
        ? { ok: false, status_code: 400, error: `bad key ${SECRET} (${encodeURIComponent(SECRET)})` }
        : { ok: false, status_code: 401, error: "unauthorized" }))
    })
    const cohere = draftOf({ deployment_mode: "cloud", provider_preset: "cohere", backend: "cohere_v2", base_url: "https://api.cohere.com" })
    const { result, rerender } = renderDiscovery(cohere, presetById("cohere"))
    await waitFor(() => expect(result.current.state.status).toBe("ready"))
    expect(discoverCalls(stub)).toHaveLength(1)

    for (const key of ["c", "co-live", SECRET]) rerender({ draft: { ...cohere, api_key: key } })
    expect(result.current.state).toEqual({ status: "loading" })
    await waitFor(() => expect(discoverCalls(stub)).toHaveLength(2))
    await waitFor(() => expect(result.current.state.status).toBe("ready"))
    await sleep(SETTLE_MS)
    expect(discoverCalls(stub)).toHaveLength(2)
    expect(discoverCalls(stub)[1]?.body).toMatchObject({ provider_preset: "cohere", api_key: SECRET })
    const state = result.current.state
    expect(state.status === "ready" ? state.response.error : null).toBe("bad key [redacted] ([redacted])")
  })
})
