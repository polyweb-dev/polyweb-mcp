import { describe, expect, it } from "vitest"
import { filtersFromSearch, filtersToSearch } from "./activityFilters"

describe("activityFilters", () => {
  it("reads known operation, outcome, and provider values from the query", () => {
    expect(filtersFromSearch(new URLSearchParams("operation=fetch&outcome=partial&provider=Firecrawl"))).toEqual({
      operation: "fetch",
      outcome: "partial",
      provider: "firecrawl",
    })
    expect(filtersFromSearch(new URLSearchParams("provider=youcom")).provider).toBe("you")
  })

  it("reads a missing or unknown value as every value", () => {
    expect(filtersFromSearch(new URLSearchParams("operation=answer&outcome=&provider=all"))).toEqual({
      operation: null,
      outcome: null,
      provider: null,
    })
    expect(filtersFromSearch(new URLSearchParams("provider=bad provider!")).provider).toBeNull()
  })

  it("writes the filters, omits every-value filters, and keeps other params", () => {
    const next = filtersToSearch(new URLSearchParams("operation=fetch&provider=exa&keep=1"), {
      operation: null,
      outcome: "error",
      provider: "firecrawl",
    })
    expect(next.toString()).toBe("provider=firecrawl&keep=1&outcome=error")
    const cleared = filtersToSearch(next, { operation: null, outcome: null, provider: null })
    expect(cleared.toString()).toBe("keep=1")
  })
})
