import { afterEach, describe, expect, it, vi } from "vitest"
import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { err, ok } from "@/test/fetchMock"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { settingsResolutionFixture } from "@/test/settingsFixtures"
import { installWorkspaceStub, renderInProject } from "@/test/workspaceHarness"
import { EMPTY_SECRET_DRAFTS } from "../../model/systemCacheForm"
import { ProjectSettingsPage } from "../ProjectSettingsPage"
import { SystemClassifierCard } from "./SystemClassifierCard"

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
  estimated_savings_usd: 0.42,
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
      estimated_savings_usd: 0.2,
    },
  ],
  hot_queries: [],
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
    qdrant_grpc_port: 6334,
    qdrant_prefer_grpc: true,
    qdrant_collection: "polyweb_semantic_cache",
    qdrant_credential_id: null,
    retrieval_mode: "hybrid",
    embedding_backend: "tei",
    embedding_base_url: "http://tei-embedder:8080",
    embedding_model: "jinaai/jina-embeddings-v2-small-en",
    embedding_dimensions: 512,
    embedding_credential_id: null,
    rerank_backend: "http",
    rerank_protocol: "tei",
    rerank_base_url: "http://tei-reranker:8080",
    rerank_model: "cross-encoder/ms-marco-MiniLM-L6-v2",
    rerank_credential_id: null,
    classifier_backend: "systemone_mock",
    classifier_base_url: null,
    classifier_model: null,
    classifier_credential_id: null,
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

function installCachingStub() {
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
      return ok(SYSTEM_CONFIG_FIXTURE)
    }
    if (req.method === "PUT" && req.url === SYSTEM_CONFIG_URL) {
      return ok({ ...SYSTEM_CONFIG_FIXTURE, revision: 3, namespace_reset_notice: true })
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
      return ok({
        target: "vector_store",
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
        stale_after_seconds: 43200,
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

describe("ProjectSettingsPage Caching tab", () => {
  it("opens the Caching tab with metrics, entries, Qdrant config, connection test, and SystemOne tester", async () => {
    const stub = installCachingStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)

    await user.click(await screen.findByRole("tab", { name: "Caching" }))

    expect(await screen.findByText("Cache performance")).toBeInTheDocument()
    expect(screen.getAllByText("62.5%").length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText("$0.42")).toBeInTheDocument()
    expect(screen.getByText("64.8× faster")).toBeInTheDocument()
    expect(screen.getByText("reciprocal rank fusion algorithm")).toBeInTheDocument()
    expect(screen.getByText("System cache infrastructure")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Run cleanup sweep" }))
    expect(await screen.findByText("Removed 3 entries")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Pin reciprocal rank fusion algorithm" }))
    await waitFor(() =>
      expect(
        stub.requests.some(
          (req) => req.method === "PATCH" && req.url.endsWith("/cache/entries/entry-1")
        )
      ).toBe(true)
    )

    const testButtons = screen.getAllByRole("button", { name: "Test connection" })
    await user.click(testButtons[0]!)
    expect(await screen.findByText("Qdrant healthy (1 collection)")).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Classify" }))
    expect(await screen.findByText(/Technical reference query/)).toBeInTheDocument()
  })

  it("shows namespace-reset warning and saves updated system cache infrastructure", async () => {
    const stub = installCachingStub()
    const user = userEvent.setup()
    renderInProject(<ProjectSettingsPage accountId="acc" />)

    await user.click(await screen.findByRole("tab", { name: "Caching" }))
    const dims = await screen.findByLabelText("Dimensions")
    await user.clear(dims)
    await user.type(dims, "768")

    expect(
      await screen.findByText(/isolates a fresh vector namespace/i)
    ).toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Save infrastructure" }))
    expect(
      await screen.findByText(/new vector namespace is active/i)
    ).toBeInTheDocument()
    expect(
      stub.requests.some((req) => req.method === "PUT" && req.url === SYSTEM_CONFIG_URL)
    ).toBe(true)
  })

  it("configures remote SystemOne HTTP classifier, vault key rotation/clearing, and capacity budgets", () => {
    const onPatch = vi.fn()
    const onSecretPatch = vi.fn()
    const onTestClassifier = vi.fn()
    const baseConfig = {
      backend: "sqlite" as const,
      qdrantUrl: null,
      qdrantGrpcPort: 6334,
      qdrantPreferGrpc: true,
      qdrantCollection: "polyweb_semantic_cache",
      qdrantCredentialId: null,
      retrievalMode: "hybrid" as const,
      embeddingBackend: "none" as const,
      embeddingBaseUrl: null,
      embeddingModel: null,
      embeddingDimensions: 512,
      embeddingCredentialId: null,
      rerankBackend: "none" as const,
      rerankProtocol: "tei" as const,
      rerankBaseUrl: null,
      rerankModel: null,
      rerankCredentialId: null,
      classifierBackend: "systemone_http" as const,
      classifierBaseUrl: "http://systemone:8090/classify",
      classifierModel: "systemone-v1",
      classifierCredentialId: null,
      lookupTimeoutMs: 500,
      maxCacheBytes: 512 * 1024 * 1024,
      maxEntries: 25000,
      cleanupIntervalSeconds: 300,
    }
    const { rerender } = render(
      <SystemClassifierCard
        config={baseConfig}
        secrets={EMPTY_SECRET_DRAFTS}
        classifierConfigured
        editable
        testingClassifier={false}
        onPatch={onPatch}
        onSecretPatch={onSecretPatch}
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

    fireEvent.change(screen.getByLabelText("Max cache size (MB)"), { target: { value: "1024" } })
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
      <SystemClassifierCard
        config={baseConfig}
        secrets={{ ...EMPTY_SECRET_DRAFTS, clearClassifier: true }}
        classifierConfigured
        editable
        testingClassifier
        onPatch={onPatch}
        onSecretPatch={onSecretPatch}
        onTestClassifier={onTestClassifier}
      />
    )
    expect(screen.getByText("Will clear on save")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Testing…" })).toBeDisabled()
  })
})
