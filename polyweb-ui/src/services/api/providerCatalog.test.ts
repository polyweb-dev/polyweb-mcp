import { describe, it, expect } from "vitest"
import { PROVIDER_CATALOG, catalogNameOf, catalogEntryForId } from "./providerCatalog"
import type { Capability } from "@/domains/providers"

/**
 * RED: `src/services/api/providerCatalog.ts` does not exist yet. The
 * Developer creates `StaticProviderMeta` + `PROVIDER_CATALOG` with exactly
 * the 8 entries below (UI ids; youcom maps to backend id "you").
 */
describe("PROVIDER_CATALOG", () => {
  const expected: Array<{ id: string; backendId: string; capabilities: Capability[] }> = [
    { id: "brave", backendId: "brave", capabilities: ["search"] },
    { id: "keenable", backendId: "keenable", capabilities: ["search", "fetch", "keyless_tier"] },
    { id: "tavily", backendId: "tavily", capabilities: ["search", "fetch", "extract"] },
    { id: "exa", backendId: "exa", capabilities: ["search", "fetch", "neural_search"] },
    {
      id: "firecrawl",
      backendId: "firecrawl",
      capabilities: ["search", "fetch", "live_crawl"],
    },
    {
      id: "youcom",
      backendId: "you",
      capabilities: ["search", "fetch", "live_crawl"],
    },
    { id: "parallel", backendId: "parallel", capabilities: ["search", "extract", "fetch"] },
    { id: "tinyfish", backendId: "tinyfish", capabilities: ["search", "fetch"] },
    { id: "serper", backendId: "serper", capabilities: ["search", "fetch"] },
    { id: "scrapecreators", backendId: "scrapecreators", capabilities: ["search", "fetch"] },
  ]

  it("contains exactly 10 static entries", () => {
    expect(PROVIDER_CATALOG).toHaveLength(10)
  })

  it("uses the pinned UI ids in registry order", () => {
    expect(PROVIDER_CATALOG.map((entry) => entry.id)).toEqual(
      expected.map((entry) => entry.id)
    )
  })

  it("maps youcom to backend id 'you' and every other id to itself", () => {
    for (const entry of expected) {
      const actual = PROVIDER_CATALOG.find((candidate) => candidate.id === entry.id)!
      expect(actual.backendId).toBe(entry.backendId)
    }
  })

  it("pins the exact capability set per provider", () => {
    for (const entry of expected) {
      const actual = PROVIDER_CATALOG.find((candidate) => candidate.id === entry.id)!
      expect([...actual.capabilities].sort()).toEqual([...entry.capabilities].sort())
    }
  })

  it("exposes static display metadata with no backend-dependent state", () => {
    for (const entry of PROVIDER_CATALOG) {
      expect(typeof entry.name).toBe("string")
      expect(entry.name.length).toBeGreaterThan(0)
      expect(typeof entry.description).toBe("string")
      expect(entry.description.length).toBeGreaterThan(0)
      expect(entry.baseUrl).toMatch(/^https:\/\//)
      expect(typeof entry.authHeaderName).toBe("string")
      expect(entry.authHeaderName.length).toBeGreaterThan(0)
    }
  })

  it("never invents providers beyond the canonical ten", () => {
    const ids = new Set(PROVIDER_CATALOG.map((entry) => entry.id))
    expect(ids.size).toBe(10)
    for (const extra of ["google", "bing", "openai", "custom"]) {
      expect(ids.has(extra)).toBe(false)
    }
  })

  it("maps aggregated provider id to 'All Providers' and known providers to their name", () => {
    expect(catalogNameOf("aggregated")).toBe("All Providers")
    expect(catalogNameOf("brave")).toBe("Brave Search")
    expect(catalogNameOf("exa")).toBe("Exa")
    expect(catalogNameOf("tinyfish")).toBe("Tinyfish")
    expect(catalogNameOf("serper")).toBe("Serper")
    expect(catalogNameOf("scrapecreators")).toBe("ScrapeCreators")
    expect(catalogNameOf("unknown_id")).toBeUndefined()
  })

  describe("Tinyfish catalog specification", () => {
    it("exposes canonical metadata for tinyfish", () => {
      const entry = PROVIDER_CATALOG.find((p) => p.id === "tinyfish")
      expect(entry).toBeDefined()
      expect(entry).toEqual({
        id: "tinyfish",
        backendId: "tinyfish",
        name: "Tinyfish",
        description:
          "Web infrastructure for AI agents with structured search and clean markdown content extraction.",
        baseUrl: "https://api.search.tinyfish.ai",
        authHeaderName: "X-API-Key",
        capabilities: ["search", "fetch"],
      })
    })

    it("resolves tinyfish via catalogEntryForId by UI id and backend id", () => {
      const byUiId = catalogEntryForId("tinyfish")
      expect(byUiId).toBeDefined()
      expect(byUiId?.name).toBe("Tinyfish")

      const byBackendId = catalogEntryForId("tinyfish")
      expect(byBackendId?.id).toBe("tinyfish")
      expect(byBackendId?.capabilities).toEqual(["search", "fetch"])
    })

    it("verifies capabilities include both search and fetch but exclude quota, keyless, and live_crawl", () => {
      const entry = PROVIDER_CATALOG.find((p) => p.id === "tinyfish")!
      expect(entry.capabilities).toContain("search")
      expect(entry.capabilities).toContain("fetch")
      expect(entry.capabilities).not.toContain("quota" as Capability)
      expect(entry.capabilities).not.toContain("live_crawl" as Capability)
      expect(entry.capabilities).not.toContain("keyless_tier" as Capability)
      expect(entry.capabilities).toHaveLength(2)
    })

    it("verifies HTTPS baseUrl and exact header name X-API-Key", () => {
      const entry = PROVIDER_CATALOG.find((p) => p.id === "tinyfish")!
      expect(entry.baseUrl).toBe("https://api.search.tinyfish.ai")
      expect(entry.authHeaderName).toBe("X-API-Key")
    })
  })

  it("exposes canonical metadata for serper", () => {
    const entry = catalogEntryForId("serper")
    expect(entry).toEqual({
      id: "serper",
      backendId: "serper",
      name: "Serper",
      description: "Fast Google Search API across web, news, scholar, and URL scraping.",
      baseUrl: "https://google.serper.dev",
      authHeaderName: "X-API-KEY",
      capabilities: ["search", "fetch"],
    })
  })

  it("exposes canonical metadata for scrapecreators", () => {
    const entry = catalogEntryForId("scrapecreators")
    expect(entry).toEqual({
      id: "scrapecreators",
      backendId: "scrapecreators",
      name: "ScrapeCreators",
      description: "Social, creator, ad-library, and Google search and fetch API with prepaid credits.",
      baseUrl: "https://api.scrapecreators.com",
      authHeaderName: "x-api-key",
      capabilities: ["search", "fetch"],
    })
  })
})
