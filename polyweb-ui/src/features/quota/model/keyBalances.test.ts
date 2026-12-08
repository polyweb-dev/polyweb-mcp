import { describe, expect, it, vi } from "vitest"
import { decodeKeyBalances, listKeyBalances, syncKeyBalance } from "./keyBalances"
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
      { keyId: "key/1", label: "Work key", authMode: "api_key", oauthConnected: null, balance: { remaining: "12.50", unit: "usd", observedAt: "2026-01-01T12:00:00Z" } },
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
      remaining: "42", unit: "CREDIT", observedAt: null,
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
        balance: { remaining: "983", unit: "CREDIT", observedAt: "2026-01-01T12:00:00Z" },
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
})
