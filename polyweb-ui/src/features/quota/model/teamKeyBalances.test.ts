import { describe, expect, it } from "vitest"
import type { KeyBalance } from "./keyBalances"
import type { ProviderCardView } from "./providerCardView"
import {
  balanceRowSpan,
  isKeyBalanceExhausted,
  keyStatusBadge,
  orderKeysByTeam,
  singleTeamCoversPool,
  uniqueRefreshTargets,
} from "./teamKeyBalances"

function keyRow(overrides: Partial<KeyBalance> = {}): KeyBalance {
  return {
    keyId: "k1",
    label: "Key 1",
    authMode: "api_key",
    oauthConnected: null,
    balance: null,
    ...overrides,
  }
}

describe("teamKeyBalances", () => {
  it("groups keys belonging to the same team contiguously while keeping standalone keys in order", () => {
    const keys = [
      keyRow({ keyId: "a1", label: "Alpha Primary", teamPoolId: "team-a", teamPoolLabel: "Team Alpha" }),
      keyRow({ keyId: "solo", label: "Standalone" }),
      keyRow({ keyId: "a2", label: "Alpha Capped", teamPoolId: "team-a", teamPoolLabel: "Team Alpha" }),
      keyRow({ keyId: "b1", label: "Beta Primary", teamPoolId: "team-b", teamPoolLabel: "Team Beta" }),
    ]
    const ordered = orderKeysByTeam(keys)
    expect(ordered.map((k) => k.keyId)).toEqual(["a1", "a2", "solo", "b1"])
    expect(balanceRowSpan(ordered, 0)).toBe(2)
    expect(balanceRowSpan(ordered, 1)).toBe(0)
    expect(balanceRowSpan(ordered, 2)).toBe(1)
    expect(balanceRowSpan(ordered, 3)).toBe(1)
  })

  it("deduplicates refresh targets so a multi-key team syncs once, preferring an active sibling", () => {
    const keys = [
      keyRow({ keyId: "a1", teamPoolId: "team-a", keyStatus: "key_limit_exceeded" }),
      keyRow({ keyId: "a2", teamPoolId: "team-a", keyStatus: "active" }),
      keyRow({ keyId: "b1", teamPoolId: "team-b", keyStatus: "auth_error" }),
      keyRow({ keyId: "b2", teamPoolId: "team-b", keyStatus: "inactive" }),
      keyRow({ keyId: "solo" }),
    ]
    expect(uniqueRefreshTargets(keys).map((k) => k.keyId)).toEqual(["a2", "b1", "solo"])
  })

  it("maps per-key statuses to user-facing badges without confusing key caps with team exhaustion", () => {
    expect(keyStatusBadge("scrapecreators", keyRow({ keyStatus: "active" }))).toEqual({
      label: "Active",
      tone: "success",
    })
    expect(keyStatusBadge("scrapecreators", keyRow({ keyStatus: "key_limit_exceeded" }))).toEqual({
      label: "Key limit reached",
      tone: "danger",
    })
    expect(keyStatusBadge("scrapecreators", keyRow({ keyStatus: "auth_error" }))).toEqual({
      label: "Auth error",
      tone: "danger",
    })
    expect(keyStatusBadge("scrapecreators", keyRow({ keyStatus: "inactive" }))).toEqual({
      label: "Inactive",
      tone: "warning",
    })
    expect(keyStatusBadge("scrapecreators", null)).toBeNull()
    expect(keyStatusBadge("tavily", keyRow({ keyStatus: "active" }))).toBeNull()
  })

  it("distinguishes unknown null balance from zero or vendor_402 exhaustion", () => {
    expect(
      isKeyBalanceExhausted("scrapecreators", {
        poolId: "p",
        remaining: null,
        allowance: null,
        unit: "CREDIT",
        source: null,
        manualAnchor: false,
        observedAt: null,
      }),
    ).toBe(false)
    expect(
      isKeyBalanceExhausted("scrapecreators", {
        poolId: "p",
        remaining: "0",
        allowance: null,
        unit: "CREDIT",
        source: "vendor_api",
        manualAnchor: false,
        observedAt: null,
      }),
    ).toBe(true)
    expect(
      isKeyBalanceExhausted("scrapecreators", {
        poolId: "p",
        remaining: "25",
        allowance: null,
        unit: "CREDIT",
        source: "vendor_402",
        manualAnchor: false,
        observedAt: null,
      }),
    ).toBe(true)
    expect(
      isKeyBalanceExhausted("scrapecreators", {
        poolId: "p",
        remaining: "25000",
        allowance: null,
        unit: "CREDIT",
        source: "vendor_api",
        manualAnchor: false,
        observedAt: null,
      }),
    ).toBe(false)
  })

  it("recognizes when a single shared team covers the whole provider pool", () => {
    const view = { auth: { aggregate_pool: { remaining: "25000" } } } as ProviderCardView
    const bal = {
      poolId: "team-a",
      remaining: "25000",
      allowance: null,
      unit: "CREDIT",
      source: "vendor_api",
      manualAnchor: false,
      observedAt: null,
    }
    const singleTeam = [
      keyRow({ keyId: "a1", teamPoolId: "team-a", balance: bal }),
      keyRow({ keyId: "a2", teamPoolId: "team-a", balance: bal }),
    ]
    const mixed = [
      keyRow({ keyId: "a1", teamPoolId: "team-a", balance: bal }),
      keyRow({ keyId: "b1", teamPoolId: "team-b", balance: { ...bal, poolId: "team-b", remaining: "100" } }),
    ]
    expect(singleTeamCoversPool(singleTeam, view)).toBe(true)
    expect(singleTeamCoversPool(mixed, view)).toBe(false)
    expect(singleTeamCoversPool([keyRow({ keyId: "solo", balance: bal })], view)).toBe(false)
  })
})
