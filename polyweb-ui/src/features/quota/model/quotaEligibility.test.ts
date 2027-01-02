import { describe, expect, it } from "vitest"
import { canSetKeyBalance, isManualQuotaEligible } from "./quotaEligibility"
import type { KeyBalance } from "./keyBalances"

const apiKey = (source: string | null = null, manualAnchor = false): KeyBalance => ({
  keyId: "k1", label: "Key 1", authMode: "api_key", oauthConnected: null,
  balance: { poolId: null, remaining: "0", allowance: "10", unit: "USD", source, manualAnchor, observedAt: null },
})

describe("isManualQuotaEligible", () => {
  it("allows brave, exa, serper, and keenable while excluding tinyfish and vendor-reported providers", () => {
    for (const provider of ["brave", "exa", "serper", "keenable"]) {
      expect(isManualQuotaEligible(provider, true)).toBe(true)
      expect(isManualQuotaEligible(provider, false)).toBe(false)
    }
    for (const provider of ["tinyfish", "firecrawl", "tavily", "youcom", "unknown", "parallel", "scrapecreators"]) {
      expect(isManualQuotaEligible(provider, true)).toBe(false)
    }
  })

  it("allows per-key Set balance on manual providers, vendor_402, and active manual_anchor keys only", () => {
    for (const provider of ["brave", "exa", "serper", "keenable"]) {
      expect(canSetKeyBalance(provider, apiKey())).toBe(true)
      expect(canSetKeyBalance(provider, { ...apiKey(), authMode: "keyless" })).toBe(false)
    }
    for (const provider of ["firecrawl", "tavily", "parallel", "youcom"]) {
      expect(canSetKeyBalance(provider, apiKey("vendor_api"))).toBe(false)
      expect(canSetKeyBalance(provider, apiKey("vendor_402"))).toBe(true)
      expect(canSetKeyBalance(provider, apiKey("manual_anchor", true))).toBe(true)
      expect(canSetKeyBalance(provider, apiKey("manual_anchor", false))).toBe(false)
      expect(canSetKeyBalance(provider, apiKey("vendor_api", true))).toBe(false)
    }
    expect(canSetKeyBalance("parallel", { ...apiKey("vendor_402"), authMode: "oauth", oauthConnected: true })).toBe(false)
    expect(canSetKeyBalance("tinyfish", apiKey("vendor_402"))).toBe(false)
    expect(canSetKeyBalance("tinyfish", apiKey("manual_anchor", true))).toBe(false)
    expect(canSetKeyBalance("scrapecreators", apiKey("vendor_402"))).toBe(false)
    expect(canSetKeyBalance("scrapecreators", apiKey("manual_anchor", true))).toBe(false)
    expect(canSetKeyBalance("brave", null)).toBe(false)
  })
})
