import { describe, expect, it } from "vitest"
import { balanceLabel, type KeyPool, type VaultKey } from "@/domains/vault"
import { foldBalanceRows } from "./balanceRows"
import type { VaultRow } from "./vaultRow"

const base: VaultKey = {
  id: "", provider_type: "parallel", label: "", auth_mode: "api_key", status: "active", generation: 1,
  created_at: "", capacity: null, overcommit: true, contention_mode: "equal", pool_count: 0,
}
const samplePool: KeyPool = {
  id: "pool-1", credential_id: "x", provider_type: "parallel", project_id: "p1", label: "Legacy pool",
  rate: { limit: 60, window_seconds: 60 }, budget: null, budget_used_usd: 0, operations: ["search"], operation_limits: null,
}
const row = (id: string, label: string, auth_mode = "api_key", provider_type = "parallel"): VaultRow =>
  ({ key: { ...base, id, label, auth_mode, provider_type }, pools: [], oauth: auth_mode === "oauth" ? "connected" : null })

describe("foldBalanceRows", () => {
  it("folds the balance key into the API key it is named after", () => {
    const rows = foldBalanceRows([row("a", "Team"), row("b", "Other"), row("x", "Team balance", "oauth")])
    expect(rows.map((entry) => entry.key.id)).toEqual(["a", "b"])
    expect(rows[0]?.balance?.key.id).toBe("x")
    expect(rows[1]?.balance).toBeUndefined()
  })

  it("matches a long API key label to its truncated balance name", () => {
    const long = "L".repeat(96)
    const rows = foldBalanceRows([row("a", long), row("b", "dev-parallel"), row("x", balanceLabel(long), "oauth")])
    expect(rows.map((entry) => entry.key.id)).toEqual(["a", "b"])
    expect(rows[0]?.balance?.key.id).toBe("x")
  })

  it("folds a renamed balance key into the provider's only API key", () => {
    const rows = foldBalanceRows([row("a", "Parallel key"), row("x", "My balance login", "oauth")])
    expect(rows).toHaveLength(1)
    expect(rows[0]?.balance?.key.id).toBe("x")
  })

  it("keeps a balance key it cannot match as its own row", () => {
    const rows = foldBalanceRows([row("a", "One"), row("b", "Two"), row("x", "Renamed", "oauth")])
    expect(rows.map((entry) => entry.key.id)).toEqual(["a", "b", "x"])
  })

  it("prefers the named match and never folds two balance keys into one row", () => {
    const rows = foldBalanceRows([row("a", "Team"), row("y", "Spare", "oauth"), row("x", "Team balance", "oauth")])
    expect(rows.find((entry) => entry.key.id === "a")?.balance?.key.id).toBe("x")
    expect(rows.map((entry) => entry.key.id)).toEqual(["a", "y"])
  })

  it("leaves other providers' OAuth keys and API keys alone", () => {
    const rows = foldBalanceRows([row("t", "Tavily", "api_key", "tavily"), row("o", "Tavily balance", "oauth", "tavily")])
    expect(rows.map((entry) => entry.key.id)).toEqual(["t", "o"])
  })

  it("keeps a legacy OAuth key with existing pools as its own visible row", () => {
    const pooledOAuth: VaultRow = { ...row("x", "Parallel key balance", "oauth"), pools: [samplePool] }
    const rows = foldBalanceRows([row("a", "Parallel key"), pooledOAuth])
    expect(rows.map((entry) => entry.key.id)).toEqual(["a", "x"])
    expect(rows[0]?.balance).toBeUndefined()
  })

  it("does not arbitrarily fold one of multiple unmatched balance keys into the sole API key", () => {
    const rows = foldBalanceRows([row("a", "Parallel key"), row("x", "Old login", "oauth"), row("y", "New login", "oauth")])
    expect(rows.map((entry) => entry.key.id)).toEqual(["a", "x", "y"])
    expect(rows[0]?.balance).toBeUndefined()
  })
})
