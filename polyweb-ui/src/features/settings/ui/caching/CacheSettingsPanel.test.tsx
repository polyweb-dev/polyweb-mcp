import { useCallback, useEffect, useState } from "react"
import { afterEach, describe, expect, it, vi } from "vitest"
import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { getSystemCacheConfig } from "@/domains/cache"
import type { CacheSystemConfigResponse } from "@/domains/cache"
import type { ScopedResourceState } from "@/shared/lib/useScopedResource"
import { err, installFetchStub, ok } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { settingsResolutionFixture } from "@/test/settingsFixtures"
import { installWorkspaceStub, renderInProject } from "@/test/workspaceHarness"
import {
  EMPTY_SECRET_DRAFTS,
  buildConnectionTestRequest,
  buildSystemConfigUpdate,
} from "../../model/systemCacheForm"
import { ProjectSettingsPage } from "../ProjectSettingsPage"
import { SystemCacheClassifierAndBudgetsCard } from "./SystemCacheClassifierAndBudgetsCard"
import { SystemCacheInfraSection } from "./SystemCacheInfraSection"
import { SystemOneTester } from "./SystemOneTester"

const SETTINGS_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/settings`
const METRICS_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/metrics`
const ENTRIES_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/entries`
const CLEANUP_URL = `/api/v1/projects/${PROJECT_ALPHA_ID}/cache/cleanup`
const SYSTEM_CONFIG_URL = "/api/v1/system/cache/config"
const TEST_CONN_URL = "/api/v1/system/cache/test-connection"
const CLASSIFY_URL = "/api/v1/system/cache/systemone/classify"

const METRICS_FIXTURE = {
  window_hours: 24,
  total_lookups: 80,
  total_hits: 50,
  total_misses: 25,
  total_bypasses: 5,
  hit_rate: 0.625,
  hits_by_tier: { exact: 30, hybrid: 15, url: 5 },
  bypasses_by_reason: { realtime_query: 5 },
  estimated_savings_usd: "0.4200",
  quota_calls_avoided: 50,
  avg_hit_latency_ms: 4.1,
  avg_miss_latency_ms: 350,
  avg_passthrough_ms: 5.4,
  speedup_factor: 64.8,
  storage_entries: 12,
  storage_bytes: 163840,
  max_cache_bytes: 536870912,
  max_entries: 50000,
  head_hit_share: 0.78,
  one_hit_tail_ratio: 0.22,
  categories: [
    {
      category: "evergreen",
      entries: 8,
      pinned_entries: 1,
      payload_bytes: 120000,
      hits: 40,
      misses: 8,
      hit_rate: 0.833,
      avg_ttl_seconds: 86400,
    },
    {
      category: "dynamic",
      entries: 4,
      pinned_entries: 0,
      payload_bytes: 43840,
      hits: 10,
      misses: 17,
      hit_rate: 0.37,
      avg_ttl_seconds: 300,
    },
  ],
  timeline: [
    {
      bucket_start: "2026-12-10T01:00:00Z",
      exact_hits: 15,
      semantic_hits: 5,
      bm25_hits: 0,
      hybrid_hits: 5,
      url_hits: 2,
      misses: 10,
      bypasses: 1,
      savings_usd: "0.2000",
    },
  ],
  hot_queries: [
    {
      label: "python asyncio gather",
      kind: "search",
      provider: "tavily",
      category: "evergreen",
      hit_count: 14,
      last_accessed_at: "2026-12-10T01:55:00Z",
      estimated_savings_usd: "0.0700",
      pinned: true,
    },
  ],
  active_backend: "qdrant",
  active_retrieval_mode: "hybrid",
  embedding_fingerprint: "tei:jina-v2:512",
  generated_at: "2026-12-10T02:00:00Z",
}

const SYSTEM_CONFIG_FIXTURE = {
  revision: 2,
  config: {
    backend: "qdrant",
    qdrant_url: "http://qdrant:6333",
    qdrant_collection: "polyweb_semantic_cache",
    retrieval_mode: "hybrid",
    embedding_backend: "tei",
    embedding_base_url: "http://tei-embedder:8080",
    embedding_model: "jinaai/jina-embeddings-v2-small-en",
    embedding_dimensions: 512,
    rerank_backend: "tei",
    rerank_base_url: "http://tei-reranker:8080",
    rerank_model: "cross-encoder/ms-marco-MiniLM-L6-v2",
    classifier_backend: "systemone_mock",
    classifier_base_url: null,
    classifier_model: null,
    vault_revision: 1,
    lookup_timeout_ms: 500,
    max_cache_bytes: 536870912,
    max_entries: 50000,
    cleanup_interval_seconds: 300,
  },
  embedding_fingerprint: "tei:jinaai/jina-embeddings-v2-small-en:512",
  secrets: {
    qdrant_configured: false,
    embedding_configured: false,
    rerank_configured: false,
    classifier_configured: true,
  },
  namespace_reset_notice: false,
}

const ENTRIES_FIXTURE = {
  total: 1,
  items: [
    {
      entry_id: "entry-1",
      kind: "search",
      scope: "project",
      provider: "tavily",
      label: "reciprocal rank fusion algorithm",
      category: "evergreen",
      sub_category: "documentation",
      pinned: false,
      hit_count: 7,
      payload_bytes: 4096,
      created_at: "2026-12-10T01:00:00Z",
      expires_at: "2026-12-11T01:00:00Z",
      last_accessed_at: "2026-12-10T01:55:00Z",
      age_seconds: 300,
    },
  ],
}

interface StubOverrides {
  systemConfigGet?: () => Response
  systemConfigPut?: (body: Record<string, unknown>) => Response
}

function installCachingStub(overrides: StubOverrides = {}) {
  return installWorkspaceStub((req) => {
    if (req.method === "GET" && req.url === SETTINGS_URL) {
      return ok(settingsResolutionFixture({ projectId: PROJECT_ALPHA_ID }))
    }
    if (req.method === "GET" && req.url.startsWith(METRICS_URL)) {
      return ok(METRICS_FIXTURE)
    }
    if (req.method === "GET" && req.url.startsWith(ENTRIES_URL)) {
      return ok(ENTRIES_FIXTURE)
    }
    if (req.method === "GET" && req.url === SYSTEM_CONFIG_URL) {
      return overrides.systemConfigGet ? overrides.systemConfigGet() : ok(SYSTEM_CONFIG_FIXTURE)
    }
    if (req.method === "PUT" && req.url === SYSTEM_CONFIG_URL) {
      const body = (req.body ?? {}) as Record<string, unknown>
      if (overrides.systemConfigPut) return overrides.systemConfigPut(body)
      return ok({
        ...SYSTEM_CONFIG_FIXTURE,
        revision: Number(body.expected_revision ?? 2) + 1,
        config: body.config ?? SYSTEM_CONFIG_FIXTURE.config,
        namespace_reset_notice: true,
      })
    }
    if (req.method === "POST" && req.url === CLEANUP_URL) {
      return ok({
        expired_removed: 3,
        evicted_removed: 0,
        purged_removed: 0,
        vector_removed: 1,
        freed_bytes: 12000,
        remaining_entries: 9,
        remaining_bytes: 151840,
        ran_at: "2026-12-10T02:01:00Z",
      })
    }
    if (req.method === "POST" && req.url === TEST_CONN_URL) {
      const body = (req.body ?? {}) as Record<string, unknown>
      return ok({
        target: body.target ?? "vector_store",
        ok: true,
        latency_ms: 11.2,
        detail: "Qdrant healthy (1 collection)",
        detected_dimensions: null,
        configured_dimensions: null,
        dimension_mismatch: false,
        tested_at: "2026-12-10T02:01:00Z",
      })
    }
    if (req.method === "POST" && req.url === CLASSIFY_URL) {
      return ok({
        category: "evergreen",
        sub_category: "documentation",
        recommended_ttl_seconds: 86400,
        confidence: 0.92,
        source: "systemone_mock",
        reason: "Technical reference query",
        cacheable: true,
      })
    }
    if (req.method === "PATCH" && req.url === `${ENTRIES_URL}/entry-1`) {
      return ok({ entry_id: "entry-1", pinned: true })
    }
    return err(404, null)
  })
}

afterEach(() => vi.unstubAllGlobals())

function InfraHarness() {
  const [resource, setResource] = useState<ScopedResourceState<CacheSystemConfigResponse>>({
    status: "loading",
  })
  const load = useCallback(() => {
    void getSystemCacheConfig().then(
      (data) => setResource({ status: "ready", data }),
      (error: unknown) => setResource({ status: "error", error })
    )
  }, [])
  useEffect(() => {
    load()
  }, [load])
  return (
    <div>
      <button type="button" onClick={load}>
        Refresh
      </button>
      <SystemCacheInfraSection resource={resource} canEditSystem onSaved={load} />
    </div>
  )
}

describe("ProjectSettingsPage Caching tab", () => {
  it("opens the Caching tab with metrics, entries, target-scoped probe, and SystemOne tester", async () => {
    const stub = installCachingStub()
    renderInProject(<ProjectSettingsPage accountId="acc" />)

    fireEvent.click(await screen.findByText("Caching"))

    expect(await screen.findByText("Cache performance")).toBeInTheDocument()
    expect(screen.getAllByText("62.5%").length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText("$0.42")).toBeInTheDocument()
    expect(screen.getByText("64.8× faster")).toBeInTheDocument()
    // Top reused queries renders from real backend HotQueryStat `label`/`kind`
    expect(screen.getByText("Top reused queries")).toBeInTheDocument()
    expect(screen.getByText("python asyncio gather")).toBeInTheDocument()
    expect(screen.getByText("reciprocal rank fusion algorithm")).toBeInTheDocument()
    expect(screen.getByText("System cache infrastructure")).toBeInTheDocument()

    fireEvent.click(screen.getByText("Run cleanup sweep"))
    expect(await screen.findByText("Removed 3 entries")).toBeInTheDocument()

    fireEvent.click(screen.getByLabelText("Pin reciprocal rank fusion algorithm"))
    await waitFor(() =>
      expect(
        stub.requests.some(
          (req) => req.method === "PATCH" && req.url.endsWith("/cache/entries/entry-1")
        )
      ).toBe(true)
    )

    // Draft a Qdrant key, then test ONLY the embedding target: Qdrant draft key must NOT be sent!
    fireEvent.change(screen.getByLabelText("Qdrant API key"), { target: { value: "q-secret-draft" } })
    const testButtons = screen.getAllByText("Test connection")
    fireEvent.click(testButtons[1]!)
    await waitFor(() =>
      expect(stub.requests.some((req) => req.method === "POST" && req.url === TEST_CONN_URL)).toBe(true)
    )
    const probeReq = stub.requests.find((req) => req.method === "POST" && req.url === TEST_CONN_URL)
    const probeBody = probeReq?.body as Record<string, unknown>
    expect(probeBody.target).toBe("embedding")
    expect(probeBody.embedding_backend).toBe("tei")
    expect(probeBody.qdrant_api_key).toBeUndefined()
    expect(probeBody.rerank_api_key).toBeUndefined()

    fireEvent.click(screen.getByText("Classify"))
    expect(await screen.findByText(/Technical reference query/)).toBeInTheDocument()
  }, 15_000)

  it("clears and retypes Dimensions to exact 768, validates bounds/collection, and recovers from 409 via Refresh", async () => {
    let serverRev = 2
    let serverConfig = { ...SYSTEM_CONFIG_FIXTURE.config }
    const stub = installCachingStub({
      systemConfigGet: () => ok({ ...SYSTEM_CONFIG_FIXTURE, revision: serverRev, config: serverConfig }),
      systemConfigPut: (body) => {
        if (body.expected_revision !== serverRev) {
          return err(409, { detail: { code: "settings_revision_conflict", message: "stale" } })
        }
        serverRev += 1
        serverConfig = body.config as typeof serverConfig
        return ok({
          ...SYSTEM_CONFIG_FIXTURE,
          revision: serverRev,
          config: serverConfig,
          namespace_reset_notice: true,
        })
      },
    })
    const user = userEvent.setup({ delay: null })
    render(<InfraHarness />)

    const dims = await screen.findByLabelText("Dimensions")

    // Out-of-range value disables Save and Embedding Test connection, showing inline range error
    fireEvent.change(dims, { target: { value: "32" } })
    expect(await screen.findByText(/Enter a whole number from 64 to 4,096/i)).toBeInTheDocument()
    const testButtons = screen.getAllByText("Test connection")
    expect(testButtons[1]?.closest("button")).toBeDisabled()

    // Invalid empty/traversal collection name disables Save
    const collection = screen.getByLabelText("Collection name")
    fireEvent.change(collection, { target: { value: "../evil" } })
    expect(await screen.findByText(/Use 1–128 letters/i)).toBeInTheDocument()
    expect(screen.getByText("Save infrastructure").closest("button")).toBeDisabled()
    fireEvent.change(collection, { target: { value: "  polyweb_semantic_cache  " } })

    // Clear and type "768" via real keyboard interaction -> must send exact 768 and trimmed collection
    await user.clear(dims)
    await user.type(dims, "768")
    expect(await screen.findByText(/isolates a fresh vector namespace/i)).toBeInTheDocument()

    fireEvent.click(screen.getByText("Save infrastructure"))
    expect(await screen.findByText(/new vector namespace is active/i)).toBeInTheDocument()

    const firstPut = stub.requests.find((req) => req.method === "PUT" && req.url === SYSTEM_CONFIG_URL)
    const firstBody = firstPut?.body as {
      expected_revision: number
      config: { embedding_dimensions: number; qdrant_collection: string }
    }
    expect(firstBody.expected_revision).toBe(2)
    expect(firstBody.config.embedding_dimensions).toBe(768)
    expect(firstBody.config.qdrant_collection).toBe("polyweb_semantic_cache")

    // Simulate Admin B advancing revision to 4 with max_entries: 99000 -> Admin A's Save returns 409
    // -> Refresh clears stale draft + 409 banner and loads rev 4's max_entries: 99000 cleanly!
    serverRev = 4
    serverConfig = { ...serverConfig, max_entries: 99000 }
    fireEvent.change(screen.getByLabelText("Dimensions"), { target: { value: "1024" } })
    fireEvent.click(screen.getByText("Save infrastructure"))
    expect(await screen.findByText(/changed in another session/i)).toBeInTheDocument()

    fireEvent.click(screen.getByText("Refresh"))
    await waitFor(() =>
      expect(stub.requests.filter((r) => r.method === "GET" && r.url === SYSTEM_CONFIG_URL).length).toBeGreaterThanOrEqual(3)
    )
    expect(screen.queryByText(/changed in another session/i)).toBeNull()
    expect(screen.getByLabelText("Max cached entries")).toHaveValue(99000)
    expect(screen.getByLabelText("Dimensions")).toHaveValue(768)

    // Re-applying edit on top of rev 4 sends expected_revision=4 AND preserves Admin B's max_entries=99000!
    fireEvent.change(screen.getByLabelText("Dimensions"), { target: { value: "1024" } })
    fireEvent.click(screen.getByText("Save infrastructure"))
    expect(await screen.findByText(/new vector namespace is active/i)).toBeInTheDocument()

    const puts = stub.requests.filter((req) => req.method === "PUT" && req.url === SYSTEM_CONFIG_URL)
    const lastPutBody = puts.at(-1)?.body as {
      expected_revision: number
      config: { embedding_dimensions: number; max_entries: number }
    }
    expect(lastPutBody.expected_revision).toBe(4)
    expect(lastPutBody.config.embedding_dimensions).toBe(1024)
    expect(lastPutBody.config.max_entries).toBe(99000)
  })

  it("shows an error alert when system cache config fails with 503 instead of admin-only copy", async () => {
    installCachingStub({
      systemConfigGet: () => err(503, { detail: "cache service unavailable" }),
    })
    renderInProject(<ProjectSettingsPage accountId="acc" />)

    fireEvent.click(await screen.findByText("Caching"))
    expect(await screen.findByRole("alert")).toHaveTextContent(/Could not load system cache infrastructure/i)
    expect(screen.queryByText(/visible to system administrators/i)).toBeNull()
  })

  it("configures remote SystemOne HTTP classifier, vault key clearing, and capacity budgets", () => {
    const onPatch = vi.fn()
    const onSecretPatch = vi.fn()
    const onFieldValidity = vi.fn()
    const onTestClassifier = vi.fn()
    const baseConfig = {
      backend: "sqlite" as const,
      qdrantUrl: null,
      qdrantCollection: "polyweb_semantic_cache",
      retrievalMode: "hybrid" as const,
      embeddingBackend: "none" as const,
      embeddingBaseUrl: null,
      embeddingModel: null,
      embeddingDimensions: 512,
      rerankBackend: "none" as const,
      rerankBaseUrl: null,
      rerankModel: null,
      classifierBackend: "systemone_http" as const,
      classifierBaseUrl: "http://systemone:8090/classify",
      classifierModel: "systemone-v1",
      vaultRevision: 1,
      lookupTimeoutMs: 500,
      maxCacheBytes: 512 * 1024 * 1024,
      maxEntries: 25000,
      cleanupIntervalSeconds: 300,
    }
    const { rerender } = render(
      <SystemCacheClassifierAndBudgetsCard
        config={baseConfig}
        secrets={EMPTY_SECRET_DRAFTS}
        formKey="2:0"
        classifierConfigured
        editable
        testingClassifier={false}
        onPatch={onPatch}
        onSecretPatch={onSecretPatch}
        onFieldValidity={onFieldValidity}
        onTestClassifier={onTestClassifier}
      />
    )

    fireEvent.change(screen.getByLabelText("SystemOne model ID"), { target: { value: "systemone-v2" } })
    fireEvent.change(screen.getByLabelText("SystemOne HTTP endpoint"), { target: { value: "http://s1:8090" } })
    fireEvent.change(screen.getByLabelText("SystemOne API key"), { target: { value: "sk-sys-1" } })
    expect(screen.getByText("Stored in vault")).toBeInTheDocument()

    fireEvent.click(screen.getByLabelText("Clear stored key on save"))
    expect(onSecretPatch).toHaveBeenCalledWith({ clearClassifier: true })
    expect(onSecretPatch).toHaveBeenCalledWith({ classifier: "" })

    fireEvent.change(screen.getByLabelText("Max cache size (MiB)"), { target: { value: "1024" } })
    fireEvent.change(screen.getByLabelText("Max cached entries"), { target: { value: "50000" } })
    fireEvent.change(screen.getByLabelText("Lookup timeout (ms)"), { target: { value: "750" } })
    fireEvent.change(screen.getByLabelText("Cleanup interval (sec)"), { target: { value: "600" } })
    fireEvent.click(screen.getByRole("button", { name: "Test connection" }))

    expect(onPatch).toHaveBeenCalledWith({ classifierModel: "systemone-v2" })
    expect(onPatch).toHaveBeenCalledWith({ classifierBaseUrl: "http://s1:8090" })
    expect(onPatch).toHaveBeenCalledWith({ maxCacheBytes: 1024 * 1024 * 1024 })
    expect(onPatch).toHaveBeenCalledWith({ maxEntries: 50000 })
    expect(onPatch).toHaveBeenCalledWith({ lookupTimeoutMs: 750 })
    expect(onPatch).toHaveBeenCalledWith({ cleanupIntervalSeconds: 600 })
    expect(onTestClassifier).toHaveBeenCalledTimes(1)

    rerender(
      <SystemCacheClassifierAndBudgetsCard
        config={baseConfig}
        secrets={{ ...EMPTY_SECRET_DRAFTS, clearClassifier: true }}
        formKey="2:0"
        classifierConfigured
        editable
        testingClassifier
        onPatch={onPatch}
        onSecretPatch={onSecretPatch}
        onFieldValidity={onFieldValidity}
        onTestClassifier={onTestClassifier}
      />
    )
    expect(screen.getByText("Will clear on save")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Testing…" })).toBeDisabled()
  })

  it("builds target-scoped probe requests without leaking sibling draft keys", () => {
    const cfg = {
      backend: "qdrant" as const,
      qdrantUrl: "http://127.0.0.1:6333",
      qdrantCollection: "polyweb_vec",
      retrievalMode: "hybrid" as const,
      embeddingBackend: "tei" as const,
      embeddingBaseUrl: "http://127.0.0.1:8081",
      embeddingModel: "bge-small",
      embeddingDimensions: 384,
      rerankBackend: "tei" as const,
      rerankBaseUrl: "http://127.0.0.1:8082",
      rerankModel: "bge-reranker",
      classifierBackend: "systemone_http" as const,
      classifierBaseUrl: "http://127.0.0.1:8090",
      classifierModel: "s1",
      vaultRevision: 1,
      lookupTimeoutMs: 500,
      maxCacheBytes: 512 * 1024 * 1024,
      maxEntries: 25000,
      cleanupIntervalSeconds: 300,
    }
    const secrets = {
      ...EMPTY_SECRET_DRAFTS,
      qdrant: "qd-key",
      embedding: "emb-key",
      rerank: "rr-key",
      classifier: "cls-key",
    }
    expect(
      buildConnectionTestRequest("vector_store", { ...cfg, qdrantCollection: "  polyweb_vec  " }, secrets)
    ).toEqual({
      target: "vector_store",
      backend: "qdrant",
      qdrantUrl: "http://127.0.0.1:6333",
      qdrantCollection: "polyweb_vec",
      qdrantApiKey: "qd-key",
    })
    // Switching backend to sqlite omits hidden/invalid Qdrant fields from probe and falls back safely on save!
    expect(
      buildConnectionTestRequest(
        "vector_store",
        { ...cfg, backend: "sqlite", qdrantCollection: "../evil" },
        secrets
      )
    ).toEqual({
      target: "vector_store",
      backend: "sqlite",
    })
    expect(
      buildSystemConfigUpdate(
        {
          revision: 2,
          config: cfg,
          embeddingFingerprint: null,
          secrets: {
            qdrantConfigured: false,
            embeddingConfigured: false,
            rerankConfigured: false,
            classifierConfigured: false,
          },
          namespaceResetNotice: false,
        },
        { ...cfg, backend: "sqlite", qdrantCollection: "../evil" },
        EMPTY_SECRET_DRAFTS
      ).config.qdrantCollection
    ).toBe("polyweb_vec")
    expect(buildConnectionTestRequest("embedding", cfg, secrets)).toEqual({
      target: "embedding",
      embeddingBackend: "tei",
      embeddingBaseUrl: "http://127.0.0.1:8081",
      embeddingModel: "bge-small",
      embeddingDimensions: 384,
      embeddingApiKey: "emb-key",
    })
    expect(buildConnectionTestRequest("rerank", cfg, secrets)).toEqual({
      target: "rerank",
      rerankBackend: "tei",
      rerankBaseUrl: "http://127.0.0.1:8082",
      rerankModel: "bge-reranker",
      rerankApiKey: "rr-key",
    })
    expect(buildConnectionTestRequest("classifier", cfg, EMPTY_SECRET_DRAFTS)).toEqual({
      target: "classifier",
      classifierBackend: "systemone_http",
      classifierBaseUrl: "http://127.0.0.1:8090",
      classifierModel: "s1",
    })
  })

  it("classifies queries via SystemOneTester chip click, Enter key, Bypass result, and error state", async () => {
    let call = 0
    installFetchStub((req) => {
      if (req.method === "POST" && req.url === CLASSIFY_URL) {
        call += 1
        if (call === 1) {
          return ok({
            category: "evergreen",
            sub_category: "api_documentation",
            recommended_ttl_seconds: 86400,
            confidence: 0.96,
            source: "systemone_mock",
            reason: "Stable reference docs",
            cacheable: true,
          })
        }
        if (call === 2) {
          return ok({
            category: "realtime",
            sub_category: "live_market_quote",
            recommended_ttl_seconds: 0,
            confidence: 0.99,
            source: "systemone_mock",
            reason: "Live ticker bypasses cache",
            cacheable: false,
          })
        }
        return err(502, { detail: "SystemOne unreachable" })
      }
      return err(404, { detail: `Unexpected ${req.method} ${req.url}` })
    })
    const user = userEvent.setup()
    render(<SystemOneTester backend="systemone_mock" />)

    await user.click(screen.getByRole("button", { name: "Classify" }))
    expect(await screen.findByText(/Stable reference docs/i)).toBeInTheDocument()
    expect(screen.getByText(/TTL 1d/i)).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "AAPL stock price right now" }))
    expect(await screen.findByText(/TTL Bypass/i)).toBeInTheDocument()

    const input = screen.getByLabelText("Sample query for volatility classification")
    await user.clear(input)
    await user.type(input, "failing query{Enter}")
    expect(await screen.findByRole("alert")).toHaveTextContent(/Classification probe failed/i)
  })
})
