import { describe, expect, it } from "vitest"
import { emptyBalanceText, keySourceText, nativeFigure, percentLabel, percentTone } from "./balanceFigure"
import type { KeyBalance } from "./keyBalances"

const key = (authMode: KeyBalance["authMode"]): KeyBalance => ({ keyId: "k", label: "dev", authMode, oauthConnected: null, balance: null })

describe("balanceFigure", () => {
  it("keeps the bands of the retired bars: above 75 healthy, 25 through 75 warning, below 25 danger", () => {
    expect([100, 75.1, 75, 25, 24.9, 0].map(percentTone)).toEqual(["healthy", "healthy", "warning", "warning", "danger", "danger"])
    expect([100, 95, 33.333, 0.5].map(percentLabel)).toEqual(["100%", "95%", "33.3%", "0.5%"])
  })

  it("shows USD as dollars only and credits as counts with the USD value kept for hover", () => {
    expect(nativeFigure("37.5", "50", "USD", null)).toEqual({ amount: "$37.50", total: "$50.00", unit: null, usd: null })
    const credits = nativeFigure("997", "1000", "CREDIT", { native_usd_per_unit: "0.008", cost_basis: "paygo_reference", price_version: "p", source: "documented", estimated: true })
    expect(credits).toMatchObject({ amount: "997", total: "1,000", unit: "credits" })
    expect(credits.usd).toBe("≈ $7.98 value")
    expect(nativeFigure("40", null, "REQUEST", null)).toMatchObject({ amount: "40", total: null, unit: "requests", usd: null })
  })

  it("names every empty balance instead of a bare dash", () => {
    expect(emptyBalanceText("keenable", key("keyless"), false, true)).toBe("Free tier")
    expect(emptyBalanceText("tavily", key("keyless"), false, false)).toBe("Rate-limited")
    expect(emptyBalanceText("keenable", null, true, true)).toBe("Free tier")
    expect(emptyBalanceText("serper", key("api_key"), false, false)).toBe("Not set")
    expect(emptyBalanceText("parallel", key("api_key"), false, false)).toBe("Not checked")
    expect(emptyBalanceText("parallel", null, false, false)).toBe("Not checked")
    expect(emptyBalanceText("serper", null, false, false)).toBe("Not set")
    expect(emptyBalanceText("tinyfish", key("api_key"), false, true)).toBe("Free tier")
    // A keyed row of a free provider that takes a manual balance invites Set balance.
    expect(emptyBalanceText("keenable", key("api_key"), false, true)).toBe("Not set")
    expect(emptyBalanceText("brave", null, false, true)).toBe("Free tier")
  })

  it("states a key balance source in the card subtitle's words", () => {
    const balance = { poolId: null, remaining: "1", allowance: null, unit: "USD", source: "vendor_api", manualAnchor: false, observedAt: null }
    expect(keySourceText(balance)).toBe("Reported by provider")
  })
})
