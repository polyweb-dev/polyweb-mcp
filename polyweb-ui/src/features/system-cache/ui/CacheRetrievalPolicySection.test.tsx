import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter } from "react-router"
import type { CacheSystemConfigResponse, SystemCacheConfig } from "@/domains/cache"
import { CacheRetrievalPolicySection } from "@/features/system-cache"
import { systemCacheConfigFixture } from "@/test/cacheFixtures"
import { err, installFetchStub, ok } from "@/test/fetchMock"

const CONFIG = "/api/v1/system/cache/config"
const CLEANUP = "/api/v1/system/cache/cleanup"

function setup(config?: Partial<SystemCacheConfig>) {
  const base = systemCacheConfigFixture(undefined, config)
  const stub = installFetchStub((req) => {
    if (req.url === CONFIG && req.method === "GET") return ok(base)
    if (req.url === CONFIG && req.method === "PUT") return ok({ ...base, revision: 2, config: (req.body as { config: CacheSystemConfigResponse["config"] }).config })
    if (req.url === CLEANUP && req.method === "POST") {
      return ok({ expired_removed: 4, evicted_removed: 0, purged_removed: 0, vector_removed: 2, freed_bytes: 12_000, remaining_entries: 96, remaining_bytes: 400_000, ran_at: "2026-12-13T00:00:00Z" })
    }
    return err(404, { detail: "unexpected" })
  })
  render(<MemoryRouter><CacheRetrievalPolicySection modelsPath="/system/models" /></MemoryRouter>)
  return { user: userEvent.setup(), puts: () => stub.requestsTo(CONFIG).filter((r) => r.method === "PUT"), stub }
}
const prerequisites = () => screen.getByRole("list", { name: "Retrieval prerequisites" })

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe("CacheRetrievalPolicySection", () => {
  it("shows the system retrieval strategy with live vector, embedding, and reranker status deep-linked to Models", async () => {
    setup()
    expect(await screen.findByRole("combobox", { name: "Retrieval strategy" })).toHaveTextContent("Hybrid")
    const items = within(prerequisites()).getAllByRole("listitem").map((item) => item.textContent)
    expect(items).toEqual(["Vector storeQdrant configured", "Embedding modelConfigured (jinaai/jina-embeddings-v2-small-en)", "RerankerConfigured (BAAI/bge-reranker-v2-m3)"])
    expect(screen.getByRole("link", { name: "Embedding model: Configured (jinaai/jina-embeddings-v2-small-en). Open Models" })).toHaveAttribute("href", "/system/models")
    expect(screen.getByRole("link", { name: "Reranker: Configured (BAAI/bge-reranker-v2-m3). Open Models" })).toHaveAttribute("href", "/system/models")
    expect(within(prerequisites()).getAllByRole("link")).toHaveLength(2)
    expect(screen.queryByRole("link", { name: "Configure one in Models" })).toBeNull()
  })

  it("flags a disabled embedding model once a dense strategy is chosen and saves only the strategy", async () => {
    const { user, puts } = setup({ backend: "sqlite", retrieval_mode: "exact_only", embedding_backend: "none", rerank_backend: "none" })
    const strategy = await screen.findByRole("combobox", { name: "Retrieval strategy" })
    expect(within(prerequisites()).getByText("SQLite ready")).toBeInTheDocument()
    expect(within(prerequisites()).getAllByText("Disabled")).toHaveLength(2)
    expect(screen.queryByRole("link", { name: "Configure one in Models" })).toBeNull()

    await user.click(strategy)
    await user.click(screen.getByRole("option", { name: /^Dense/ }))
    expect(screen.getByText(/Dense and hybrid retrieval need an embedding model/)).toBeInTheDocument()
    expect(screen.getByRole("link", { name: "Configure one in Models" })).toHaveAttribute("href", "/system/models")
    expect(screen.getByRole("link", { name: "Embedding model: Disabled. Open Models" })).toHaveAttribute("href", "/system/models")

    const pending = screen.getByRole("region", { name: "Unsaved cache policy changes" })
    expect(pending).toHaveTextContent("1 unsaved change")
    await user.click(within(pending).getByRole("button", { name: "Save cache policy" }))
    await screen.findByText("Cache policy saved")
    expect(puts()).toHaveLength(1)
    expect((puts()[0]?.body as { config: SystemCacheConfig }).config).toMatchObject({ retrieval_mode: "dense", embedding_backend: "none", backend: "sqlite" })
    expect(screen.queryByRole("region", { name: "Unsaved cache policy changes" })).toBeNull()
  })

  it("keeps an unsaved draft across same-token renders and reloads the policy and prerequisites when the reload token changes", async () => {
    let gets = 0
    const stub = installFetchStub((req) => {
      if (req.url !== CONFIG || req.method !== "GET") return err(404, { detail: "unexpected" })
      gets += 1
      return ok(gets === 1 ? systemCacheConfigFixture() : systemCacheConfigFixture({ revision: 2 }, { backend: "sqlite", rerank_backend: "none" }))
    })
    const user = userEvent.setup()
    const view = (reloadToken: number) => <MemoryRouter><CacheRetrievalPolicySection modelsPath="/system/models" reloadToken={reloadToken} /></MemoryRouter>
    const { rerender } = render(view(0))
    await user.click(await screen.findByRole("combobox", { name: "Retrieval strategy" }))
    await user.click(screen.getByRole("option", { name: /^Keyword/ }))
    const pending = () => screen.queryByRole("region", { name: "Unsaved cache policy changes" })
    expect(pending()).toHaveTextContent("1 unsaved change")

    rerender(view(0))
    expect(pending()).toHaveTextContent("1 unsaved change")
    expect(stub.requestsTo(CONFIG)).toHaveLength(1)

    rerender(view(1))
    await waitFor(() => expect(within(prerequisites()).getByText("SQLite ready")).toBeInTheDocument())
    expect(pending()).toBeNull()
    expect(screen.getByRole("combobox", { name: "Retrieval strategy" })).toHaveTextContent("Hybrid")
    expect(screen.getByRole("link", { name: "Reranker: Disabled. Open Models" })).toHaveAttribute("href", "/system/models")
    expect(stub.requestsTo(CONFIG)).toHaveLength(2)
  })

  it("edits capacity and timeout budgets and confirms the expired-entry sweep", async () => {
    const { user, puts, stub } = setup()
    await screen.findByRole("combobox", { name: "Retrieval strategy" })
    expect(screen.queryByRole("spinbutton", { name: "Lookup timeout (ms)" })).toBeNull()
    await user.click(screen.getByRole("button", { name: "Capacity, timeouts & maintenance" }))

    const timeout = screen.getByRole("spinbutton", { name: "Lookup timeout (ms)" })
    const maxSize = screen.getByRole("spinbutton", { name: "Max cache size (MB)" })
    expect(screen.getByRole("spinbutton", { name: "Max cached entries" })).toBeInTheDocument()
    expect(screen.getByRole("spinbutton", { name: "Cleanup interval (s)" })).toBeInTheDocument()
    await user.clear(timeout)
    await user.type(timeout, "750")
    await user.clear(maxSize)
    await user.type(maxSize, "1024")
    const pending = screen.getByRole("region", { name: "Unsaved cache policy changes" })
    expect(pending).toHaveTextContent("2 unsaved changes")
    await user.click(within(pending).getByRole("button", { name: "Save cache policy" }))
    await screen.findByText("Cache policy saved")
    expect((puts()[0]?.body as { config: SystemCacheConfig }).config).toMatchObject({ lookup_timeout_ms: 750, max_cache_bytes: 1024 * 1_048_576 })

    await user.click(screen.getByRole("button", { name: "Sweep expired entries" }))
    const dialog = screen.getByRole("dialog", { name: "Sweep expired cache entries" })
    await user.click(within(dialog).getByRole("button", { name: "Sweep expired entries" }))
    await screen.findByText("Removed 4 expired entries")
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull())
    expect(stub.requestsTo(CLEANUP)).toHaveLength(1)
  })
})
