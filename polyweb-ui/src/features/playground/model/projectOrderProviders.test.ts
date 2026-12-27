import { describe, expect, it } from "vitest"
import type { ProviderTypeView } from "@/domains/providers"
import type { ProjectOrder } from "@/domains/routing"
import { projectOrderProviders } from "./projectOrderProviders"

function provider(providerType: string, systemEnabledOperations: ("search" | "fetch")[], killSwitch = false): ProviderTypeView {
  return {
    providerType, name: providerType, keyless: false, capability: ["search", "fetch"],
    killSwitch, systemEnabledOperations,
    credentials: [], bindings: [], effectiveOperations: [],
  }
}

describe("projectOrderProviders", () => {
  it("uses the two orders, system switches and pool eligibility instead of legacy bindings", () => {
    const item = (id: string) => ({ provider: id, name: id, callCostUsd: null, keyless: false })
    const order: ProjectOrder = {
      revision: 1,
      search: { strategy: "custom", hasSavedCustom: true, notAllowed: ["keenable"], providers: [
        item("you"), item("keenable"), item("exa"), item("scrapecreators"),
      ] },
      fetch: { strategy: "custom", hasSavedCustom: true, notAllowed: [], providers: [
        item("exa"), item("keenable"), item("you"), item("scrapecreators"),
      ] },
    }
    const result = projectOrderProviders(order, [
      provider("you", ["search", "fetch"]), provider("keenable", ["search", "fetch"]),
      provider("exa", ["fetch"]), provider("scrapecreators", [], true),
    ])
    expect(result.byOperation.search.map((entry) => entry.id)).toEqual(["youcom"])
    expect(result.byOperation.fetch.map((entry) => entry.id)).toEqual(["exa", "keenable", "youcom"])
    expect(result.providers.find((entry) => entry.id === "youcom")?.effectiveOperations).toEqual(["search", "fetch"])
    expect(result.systemDisabledByOperation.search.map((entry) => entry.id)).toEqual(["exa", "scrapecreators"])
    expect(result.systemDisabledByOperation.fetch.map((entry) => entry.id)).toEqual(["scrapecreators"])
  })
})
