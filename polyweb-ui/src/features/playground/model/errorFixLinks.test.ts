import { describe, expect, it } from "vitest"
import { canOpenFixLink, errorFixLinks } from "./errorFixLinks"

describe("errorFixLinks", () => {
  it("points an empty balance at balances and keys", () => {
    expect(errorFixLinks("Provider returned 402: insufficient balance", "p1").map((link) => link.to)).toEqual(["/system/quotas", "/account/keys"])
  })

  it("points a refused key at the keys and a rate limit at the providers", () => {
    expect(errorFixLinks("401 Unauthorized", "p1")).toEqual([{ label: "Update the key", to: "/account/keys" }])
    expect(errorFixLinks("Rate limited by provider", "p1")).toEqual([{ label: "Review providers", to: "/p/p1/providers" }])
  })

  it("offers nothing for an unrelated error", () => {
    expect(errorFixLinks("Something broke", "p1")).toEqual([])
  })

  it("matches real backend adapter messages for 402 credit exhaustion and 429 limits", () => {
    // Exa 402 (src/polyweb/adapters/exa.py:850)
    expect(errorFixLinks("Exa credits or spend budget exhausted. Wait until monthly reset or top up.", "p1").map((link) => link.to))
      .toEqual(["/system/quotas", "/account/keys"])
    // You.com 429 spend cap (src/polyweb/adapters/youcom.py:332)
    expect(errorFixLinks("API key spend cap exceeded", "p1").map((link) => link.to))
      .toEqual(["/system/quotas", "/account/keys"])
    // Tavily 429 (src/polyweb/adapters/tavily.py:979)
    expect(errorFixLinks("usage limit exceeded", "p1"))
      .toEqual([{ label: "Review providers", to: "/p/p1/providers" }])
  })

  it("offers only the fix pages the caller can open", () => {
    const links = [...errorFixLinks("402 insufficient balance", "p1"), ...errorFixLinks("429", "p1")]
    const member = { system: { permissions: [] }, project: { permissions: ["search.execute"] } }
    expect(links.filter((link) => canOpenFixLink(link, member))).toEqual([])
    const reader = { system: { permissions: ["system.settings.read"] }, project: { permissions: ["providers.read"] } }
    expect(links.filter((link) => canOpenFixLink(link, reader)).map((link) => link.label)).toEqual(["Check balances", "Review providers"])
    const admin = { system: { permissions: ["system.settings.read", "vault.manage"] }, project: null }
    expect(links.filter((link) => canOpenFixLink(link, admin)).map((link) => link.label)).toEqual(["Check balances", "Provider keys"])
  })
})
