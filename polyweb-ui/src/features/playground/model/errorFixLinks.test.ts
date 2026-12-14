import { describe, expect, it } from "vitest"
import { errorFixLinks } from "./errorFixLinks"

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
})
