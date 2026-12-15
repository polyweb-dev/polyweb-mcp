import { afterEach, describe, expect, it, vi } from "vitest"
import { installFetchStub, ok } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { serperIntentConfigFixture } from "@/test/settingsFixtures"
import { getSerperIntentConfig, testSerperIntentConnection, updateSerperIntentConfig } from "./serperIntentApi"

const BASE = `/api/v1/projects/${PROJECT_ALPHA_ID}/serper-intent`

afterEach(() => vi.unstubAllGlobals())

describe("serperIntentApi", () => {
  it("reads the config into a secret-free view and rejects a body without a revision", async () => {
    const stub = installFetchStub(() =>
      ok(serperIntentConfigFixture(PROJECT_ALPHA_ID, { base_url: " ", base_url_override: "http://localhost:8090", api_key_configured: true, api_key: "never" }))
    )
    const controller = new AbortController()
    const config = await getSerperIntentConfig(PROJECT_ALPHA_ID, controller.signal)

    expect(stub.requests[0]).toMatchObject({ url: `${BASE}/config`, method: "GET", signal: controller.signal })
    expect(config).toEqual({
      projectId: PROJECT_ALPHA_ID,
      revision: 4,
      systemRevision: 1,
      enabled: true,
      baseUrl: null,
      effectiveBaseUrl: "https://openrouter.ai",
      model: "typesafe/jev-1.14",
      minConfidence: 0.7,
      timeoutMs: 800,
      baseUrlOverride: "http://localhost:8090",
      systemBaseUrl: null,
      apiKeyConfigured: true,
      systemApiKeyConfigured: false,
    })

    installFetchStub(() => ok({ ...serperIntentConfigFixture(PROJECT_ALPHA_ID), revision: "4" }))
    await expect(getSerperIntentConfig(PROJECT_ALPHA_ID)).rejects.toThrow("search intent routing config could not be read")
  })

  it("PUTs the update body as given and POSTs the probe, decoding an unknown vertical as null", async () => {
    const stub = installFetchStub((req) =>
      req.method === "PUT"
        ? ok(serperIntentConfigFixture(PROJECT_ALPHA_ID, { revision: 5 }))
        : ok({ ok: true, latency_ms: 12, detail: "ready", selected_search_type: "radio", confidence: 0.5, model: "m", tested_at: "2026-12-15T10:00:00Z" })
    )
    const saved = await updateSerperIntentConfig(PROJECT_ALPHA_ID, { expected_revision: 4, base_url: null, clear_api_key: true })
    const probe = await testSerperIntentConnection(PROJECT_ALPHA_ID, { base_url: "https://openrouter.ai", model: "m" })

    expect(saved.revision).toBe(5)
    expect(stub.requests[0]).toMatchObject({ url: `${BASE}/config`, method: "PUT", body: { expected_revision: 4, base_url: null, clear_api_key: true } })
    expect(stub.requests[1]).toMatchObject({ url: `${BASE}/test-connection`, method: "POST", body: { base_url: "https://openrouter.ai", model: "m" } })
    expect(probe).toMatchObject({ ok: true, latencyMs: 12, selectedSearchType: null, confidence: 0.5 })
  })
})
