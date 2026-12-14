import { describe, expect, it, vi } from "vitest"
import { decodeKeyBalances, foldBalanceKeys, listKeyBalances, manualQuotaScopeOf, syncKeyBalance, type KeyBalance } from "./keyBalances"
import { keyBalancePrefill } from "./providerUsageFacts"
import { requestJson } from "@/shared/api/client"

vi.mock("@/shared/api/client", () => ({ requestJson: vi.fn() }))

const wire = {
  key_id: "key/1",
  label: "Work key",
  auth_mode: "api_key",
  oauth_connected: null,
  balance: { remaining: "12.50", native_unit: "usd", observed_at: "2026-01-01T12:00:00Z" },
  secret: "must-not-survive",
}

describe("key balances", () => {
  it("decodes only safe fields and accepts a missing observation", () => {
    const result = decodeKeyBalances([wire, { ...wire, key_id: "2", balance: null }])
    expect(result).toEqual([
      {
        keyId: "key/1", label: "Work key", authMode: "api_key", oauthConnected: null,
        balance: { poolId: null, remaining: "12.50", allowance: null, unit: "usd", source: null, manualAnchor: false, observedAt: "2026-01-01T12:00:00Z" },
      },
      { keyId: "2", label: "Work key", authMode: "api_key", oauthConnected: null, balance: null },
    ])
    expect(JSON.stringify(result)).not.toContain("must-not-survive")
  })

  it("decodes rows without any owner email and never carries one from an older payload", () => {
    const [clean] = decodeKeyBalances([wire])
    const [legacy] = decodeKeyBalances([{ ...wire, owner_email: "owner@example.com" }])
    expect(clean).toEqual(legacy)
    expect(JSON.stringify(legacy)).not.toContain("owner@example.com")
  })

  it("keeps native balances from the USD vault response", () => {
    const balance = {
      remaining: "42", native_unit: "CREDIT", observed_at: null,
      tiers: [{ native_unit: "CREDIT", native_remaining: "42", remaining_usd: "0.336" }],
    }
    expect(decodeKeyBalances([{ ...wire, balance }])[0]?.balance).toEqual({
      poolId: null, remaining: "42", allowance: null, unit: "CREDIT", source: null, manualAnchor: false, observedAt: null,
    })
  })

  it("decodes a valid keyless row with its balance and null oauth state", () => {
    const keyless = {
      key_id: "key-keyless",
      label: "dev-tavily-keyless",
      auth_mode: "keyless",
      oauth_connected: null,
      balance: { remaining: "983", native_unit: "CREDIT", observed_at: "2026-01-01T12:00:00Z" },
    }
    expect(decodeKeyBalances([keyless])).toEqual([
      {
        keyId: "key-keyless",
        label: "dev-tavily-keyless",
        authMode: "keyless",
        oauthConnected: null,
        balance: { poolId: null, remaining: "983", allowance: null, unit: "CREDIT", source: null, manualAnchor: false, observedAt: "2026-01-01T12:00:00Z" },
      },
    ])
  })

  it("rejects malformed responses", () => {
    expect(() => decodeKeyBalances({})).toThrow("Invalid key balance list")
    expect(() => decodeKeyBalances([null])).toThrow("Invalid key balance")
    expect(() => decodeKeyBalances(["not-an-object"])).toThrow("Invalid key balance")
    expect(() => decodeKeyBalances([[]])).toThrow("Invalid key balance")
    expect(() => decodeKeyBalances([{ ...wire, balance: [] }])).toThrow("Invalid key balance")
    expect(() => decodeKeyBalances([{ ...wire, balance: "bad" }])).toThrow("Invalid key balance")
    expect(() => decodeKeyBalances([{ ...wire, balance: { ...wire.balance, remaining: {} } }])).toThrow("Invalid key balance")
    expect(() => decodeKeyBalances([{ ...wire, auth_mode: "oauth", oauth_connected: null }])).toThrow("Invalid key balance")
    expect(() => decodeKeyBalances([{ ...wire, auth_mode: "api_key", oauth_connected: true }])).toThrow("Invalid key balance")
    expect(() => decodeKeyBalances([{ ...wire, auth_mode: "keyless", oauth_connected: true }])).toThrow("Invalid key balance")
    expect(() => decodeKeyBalances([{ ...wire, auth_mode: "keyless", oauth_connected: false }])).toThrow("Invalid key balance")
    expect(() => decodeKeyBalances([{ ...wire, auth_mode: "unknown" }])).toThrow("Invalid key balance")
  })

  it.each([true, false])("decodes OAuth connection state %s", (connected) => {
    expect(decodeKeyBalances([{ ...wire, auth_mode: "oauth", oauth_connected: connected }])[0])
      .toMatchObject({ authMode: "oauth", oauthConnected: connected })
  })

  it("uses encoded provider and key paths for reads and sync", async () => {
    vi.mocked(requestJson).mockResolvedValueOnce([wire]).mockResolvedValueOnce({ status: "synced" })
    const signal = new AbortController().signal
    await expect(listKeyBalances("youcom", signal)).resolves.toHaveLength(1)
    await syncKeyBalance("youcom", "key/1")
    expect(requestJson).toHaveBeenNthCalledWith(1, "/api/v1/providers/you/limits/keys", { signal })
    expect(requestJson).toHaveBeenNthCalledWith(2, "/api/v1/providers/you/limits/keys/key%2F1/sync", { method: "POST" })
  })

  it("decodes pool scope, allowance, source, manualAnchor and extracts manual-quota scope", () => {
    const [pooled, unpooled, empty] = decodeKeyBalances([
      {
        ...wire,
        key_id: "k-pool",
        balance: {
          pool_id: "exa:keyed:usd#pool:11111111-2222-3333-4444-555555555555",
          remaining: "4.50", allowance: "10.00", native_unit: "USD",
          source: "vendor_402", manual_anchor: true, observed_at: "2026-01-01T12:00:00Z",
        },
      },
      { ...wire, key_id: "k-cred", balance: { ...wire.balance, pool_id: "exa:keyed:usd#cred:k-cred" } },
      { ...wire, key_id: "k-empty", balance: null },
    ])
    expect(pooled?.balance).toEqual({
      poolId: "exa:keyed:usd#pool:11111111-2222-3333-4444-555555555555",
      remaining: "4.50", allowance: "10.00", unit: "USD",
      source: "vendor_402", manualAnchor: true, observedAt: "2026-01-01T12:00:00Z",
    })
    expect(manualQuotaScopeOf(pooled!)).toEqual({ poolId: "11111111-2222-3333-4444-555555555555" })
    expect(manualQuotaScopeOf(unpooled!)).toEqual({ credentialId: "k-cred" })
    expect(manualQuotaScopeOf(empty!)).toEqual({ credentialId: "k-empty" })
    expect(() => decodeKeyBalances([{ ...wire, balance: { ...wire.balance, manual_anchor: "yes" } }])).toThrow("Invalid key balance")
  })

  it("prefills strictly from the key's own allowance and remaining without inheriting provider totals", () => {
    const [withAllowance, withoutAllowance] = decodeKeyBalances([
      { ...wire, key_id: "k1", balance: { remaining: "4.50", allowance: "10.00", native_unit: "USD", observed_at: null } },
      { ...wire, key_id: "k2", balance: { remaining: "4.50", allowance: null, native_unit: "USD", observed_at: null } },
    ])
    expect(keyBalancePrefill(withAllowance!)).toEqual({ allowance: "10.00", remaining: "4.50" })
    expect(keyBalancePrefill(withoutAllowance!)).toBeNull()
  })
})

const row = (keyId: string, label: string, authMode: KeyBalance["authMode"]): KeyBalance =>
  ({ keyId, label, authMode, oauthConnected: authMode === "oauth" ? true : null, balance: null })

describe("foldBalanceKeys", () => {
  it("folds a Parallel balance key into its API key, even when the label was cut to 100 characters", () => {
    const long = "L".repeat(98)
    const keys = [row("a", long, "api_key"), row("b", `${"L".repeat(92)} balance`, "oauth"), row("c", "Other", "api_key")]
    expect(foldBalanceKeys("parallel", keys).map((key) => [key.keyId, key.label])).toEqual([["b", long], ["c", "Other"]])
  })

  it("keeps every row of a provider without a balance-only connection", () => {
    const keys = [row("a", "Main", "api_key"), row("b", "Main balance", "oauth")]
    expect(foldBalanceKeys("tavily", keys)).toEqual(keys)
  })
})
