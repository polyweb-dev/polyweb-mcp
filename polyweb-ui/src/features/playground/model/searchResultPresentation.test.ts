import { describe, expect, it } from "vitest"
import { toPlaygroundResultView } from "./searchResultPresentation"
import type { SearchResult } from "@/domains/execution"

function playgroundResult(overrides: Partial<SearchResult> = {}): SearchResult {
  return {
    id: "r1",
    providerId: "tavily",
    providerName: "Tavily",
    title: "Distributed consensus explained",
    url: "https://www.example.com/consensus",
    snippet: "A practical guide to distributed consensus algorithms.",
    relevanceScore: 0.85,
    ...overrides,
  }
}

/**
 * toPlaygroundResultView (PLAN §3): one execution result in the shared
 * presentation. The match score stays a percentage and the recorded published
 * date is kept; contributor order is recorded order, never sorted.
 */
describe("toPlaygroundResultView", () => {
  it("keeps the match score as a percent value", () => {
    const view = toPlaygroundResultView(playgroundResult({ relevanceScore: 0.85 }))

    expect(view.score).toEqual({ label: "Score", value: 0.85, format: "percent" })
  })

  it("keeps the recorded published date", () => {
    const view = toPlaygroundResultView(
      playgroundResult({ publishedDate: "2024-05-01" })
    )

    expect(view.publishedDate).toBe("May 1, 2024")
  })

  it("removes markdown from result snippets", () => {
    const view = toPlaygroundResultView(playgroundResult({
      snippet: "## [Title](https://example.com)\n**English:** a *result*",
    }))
    expect(view.snippet).toBe("Title\nEnglish: a result")
  })

  it("removes table delimiters from excerpts and keeps escaped literal pipes", () => {
    const view = toPlaygroundResultView(playgroundResult({
      snippet: "| Description | **English:** astronomy |\n| :--- | ---: |\n| Notes | A \\| B |",
    }))
    expect(view.snippet).toBe("English: astronomy\n\nNotes A | B")
    expect(toPlaygroundResultView(playgroundResult({ snippet: "Use cat | head" })).snippet).toBe("Use cat | head")
    expect(toPlaygroundResultView(playgroundResult({ snippet: "Description English: astronomy" })).snippet).toBe("English: astronomy")
    expect(toPlaygroundResultView(playgroundResult({ snippet: "Description of astronomy" })).snippet).toBe("Description of astronomy")
  })

  it("omits the published date when the execution recorded none", () => {
    const view = toPlaygroundResultView(playgroundResult())

    expect(view.publishedDate).toBeUndefined()
  })

  it("lists every recorded engine for a multi-source hit", () => {
    const view = toPlaygroundResultView(
      playgroundResult({ providerId: "brave", sources: ["tavily", "exa"] })
    )

    expect(view.providers).toEqual([
      { id: "tavily", name: "Tavily" },
      { id: "exa", name: "Exa" },
    ])
    expect(view.attributionLabel).toBe("Provider")
  })

  it("keeps the mapped provider for a single-source hit", () => {
    const view = toPlaygroundResultView(
      playgroundResult({ providerId: "exa", sources: undefined })
    )

    expect(view.providers).toEqual([{ id: "exa", name: "Exa" }])
  })

  it("keeps the mapped provider when only one source is recorded", () => {
    const view = toPlaygroundResultView(
      playgroundResult({ providerId: "exa", sources: ["tavily"] })
    )

    expect(view.providers).toEqual([{ id: "exa", name: "Exa" }])
  })

  it("deduplicates multi-source contributors without sorting them", () => {
    const view = toPlaygroundResultView(
      playgroundResult({ providerId: "brave", sources: ["exa", "tavily", "exa"] })
    )

    expect(view.providers).toEqual([
      { id: "exa", name: "Exa" },
      { id: "tavily", name: "Tavily" },
    ])
  })

  it("maps live, homogeneous cached, minimal cached, and mixed-source item cache provenance", () => {
    const liveView = toPlaygroundResultView(
      playgroundResult({ cache: { cached: false } })
    )
    expect(liveView.cache).toEqual({
      cached: false,
      label: "Live",
      tone: "neutral",
      title: "Fetched live from upstream provider",
    })
    expect(liveView.attributionLabel).toBe("Provider")

    const cachedItem = playgroundResult({
      cache: {
        cached: true,
        tier: "hybrid",
        ageSeconds: 120,
        cachedAt: "2026-12-10T01:00:00Z",
        category: "evergreen",
        similarity: 0.94,
        matchedQuery: "reciprocal rank fusion",
      },
    })
    const homogeneous = toPlaygroundResultView(cachedItem, true, false)
    expect(homogeneous.attributionLabel).toBe("Originally from")
    expect(homogeneous.cache).toMatchObject({
      cached: true,
      label: "Cached",
      tone: "neutral",
      categoryLabel: "Evergreen",
      similarity: 0.94,
      matchedQuery: "reciprocal rank fusion",
    })
    expect(homogeneous.cache?.ageLabel).toBeUndefined()
    expect(homogeneous.cache?.title).toContain("94% match")
    expect(homogeneous.cache?.title).toContain('matched "reciprocal rank fusion"')

    const mixed = toPlaygroundResultView(cachedItem, true, true)
    expect(mixed.cache).toMatchObject({
      cached: true,
      label: "Cached · Hybrid",
      ageLabel: "2m ago",
    })

    const minimal = toPlaygroundResultView(playgroundResult({ cache: { cached: true } }), true, true)
    expect(minimal.cache).toMatchObject({
      cached: true,
      label: "Cached · Cache",
      title: "Cached result",
    })
  })
})
