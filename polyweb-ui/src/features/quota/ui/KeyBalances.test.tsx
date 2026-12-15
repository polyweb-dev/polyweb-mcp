import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { cleanup, render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { requestJson } from "@/shared/api/client"
import { KeyBalances } from "./KeyBalances"
import { KeyBalancesRefreshScope } from "../model/keyBalanceContext"

vi.mock("@/shared/api/client", () => ({ requestJson: vi.fn() }))

const key = (id: string) => ({
  key_id: id,
  label: `Key ${id}`,
  auth_mode: "api_key",
  oauth_connected: null,
  balance: { remaining: "12.50", native_unit: "usd", observed_at: "2026-01-01T12:00:00Z" },
})
const refreshDashboard = vi.fn().mockResolvedValue(undefined)

function show(isAdmin = true) {
  return render(<KeyBalances providerId="parallel" providerName="Parallel" accountId="account" isAdmin={isAdmin} refreshDashboard={refreshDashboard} />)
}

beforeEach(() => {
  vi.resetAllMocks()
  refreshDashboard.mockResolvedValue(undefined)
})
afterEach(cleanup)

describe("KeyBalances", () => {
  it("shows loading and empty states", async () => {
    vi.mocked(requestJson).mockResolvedValue([])
    show()
    expect(screen.getByRole("status")).toHaveTextContent("Loading key balances")
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull())
    expect(screen.queryByText("No key balances")).toBeNull()
  })

  it("shows an error and retries", async () => {
    vi.mocked(requestJson).mockRejectedValueOnce(new Error("failure")).mockResolvedValueOnce([])
    show()
    expect(await screen.findByRole("alert")).toHaveTextContent("Key balances unavailable")
    await userEvent.click(screen.getByRole("button", { name: "Retry" }))
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull())
    expect(screen.queryByText("No key balances")).toBeNull()
  })

  it("shows key labels, balances and refresh times, and never an owner email", async () => {
    vi.mocked(requestJson).mockResolvedValue([key("1"), { ...key("2"), balance: null }])
    show()
    expect(await screen.findByText("Key 1")).toBeInTheDocument()
    expect(screen.queryByText("owner@example.com")).toBeNull()
    expect(document.body.innerHTML).not.toContain("@")
    expect(screen.getByText(/\$12.50 left/)).toBeInTheDocument()
    expect(screen.getAllByText("—")[0]).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Refresh Parallel balances" })).toBeInTheDocument()
  })

  it("collapses more than three keys to a count", async () => {
    vi.mocked(requestJson).mockResolvedValue([key("1"), key("2"), key("3"), key("4")])
    show()
    const button = await screen.findByRole("button", { name: "Show 4 keys" })
    expect(button).toHaveAttribute("aria-expanded", "false")
    expect(screen.queryByText("Key 1")).toBeNull()
    await userEvent.click(button)
    expect(screen.getByText("Key 4")).toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Hide 4 keys" })).toHaveAttribute("aria-expanded", "true")
  })

  it("refreshes one key and reloads its balances", async () => {
    vi.mocked(requestJson).mockResolvedValueOnce([key("1")]).mockResolvedValueOnce({ status: "synced" }).mockResolvedValueOnce([key("1")])
    show()
    await userEvent.click(await screen.findByRole("button", { name: "Refresh Parallel balances" }))
    await waitFor(() => expect(refreshDashboard).toHaveBeenCalledOnce())
    expect(requestJson).toHaveBeenCalledWith("/api/v1/providers/parallel/limits/keys/1/sync", { method: "POST" })
    expect(await screen.findByText("Updated")).toBeInTheDocument()
  })

  it("refreshes all eligible keys with one control", async () => {
    vi.mocked(requestJson).mockResolvedValueOnce([key("1"), key("2")])
      .mockResolvedValueOnce({ status: "synced" }).mockResolvedValueOnce({ status: "synced" })
      .mockResolvedValueOnce([key("1"), key("2")])
    show()
    await userEvent.click(await screen.findByRole("button", { name: "Refresh Parallel balances" }))
    await waitFor(() => expect(refreshDashboard).toHaveBeenCalledOnce())
    expect(requestJson).toHaveBeenCalledWith("/api/v1/providers/parallel/limits/keys/1/sync", { method: "POST" })
    expect(requestJson).toHaveBeenCalledWith("/api/v1/providers/parallel/limits/keys/2/sync", { method: "POST" })
  })

  it("does not offer refresh when usage is not reported", async () => {
    vi.mocked(requestJson).mockResolvedValue([key("1")])
    render(<KeyBalancesRefreshScope.Provider value={false}>
      <KeyBalances providerId="parallel" providerName="Parallel" accountId="account" isAdmin refreshDashboard={refreshDashboard} />
    </KeyBalancesRefreshScope.Provider>)
    expect(await screen.findByText("Key 1")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Refresh Parallel balances" })).toBeNull()
  })

  it("shows a refresh failure without exposing the response", async () => {
    vi.mocked(requestJson).mockResolvedValueOnce([key("1")]).mockRejectedValueOnce(new Error("secret")).mockResolvedValueOnce([key("1")])
    show()
    await userEvent.click(await screen.findByRole("button", { name: "Refresh Parallel balances" }))
    expect(await screen.findByText("Refresh failed")).toBeInTheDocument()
    expect(screen.queryByText("secret")).toBeNull()
  })

  it("shows a skipped refresh without claiming an update", async () => {
    vi.mocked(requestJson).mockResolvedValueOnce([key("1")])
      .mockResolvedValueOnce({ status: "skipped", reason: "cadence" })
      .mockResolvedValueOnce([key("1")])
    show()
    await userEvent.click(await screen.findByRole("button", { name: "Refresh Parallel balances" }))
    expect(await screen.findByText("Refreshed recently, try again in a minute")).toBeInTheDocument()
    expect(screen.queryByText("Updated")).toBeNull()
  })

  it("renders a keyless row balance without a refresh action it cannot support", async () => {
    const keyless = {
      key_id: "keyless-1",
      label: "dev-tavily-keyless",
      auth_mode: "keyless",
      oauth_connected: null,
      balance: { remaining: "983", native_unit: "CREDIT", observed_at: "2026-01-01T12:00:00Z" },
    }
    vi.mocked(requestJson).mockResolvedValue([keyless])
    render(<KeyBalances providerId="tavily" providerName="Tavily" accountId="account" isAdmin refreshDashboard={refreshDashboard} />)
    expect(await screen.findByText("dev-tavily-keyless")).toBeInTheDocument()
    expect(screen.getByText(/983 credits left/)).toBeInTheDocument()
    expect(screen.queryByRole("alert")).toBeNull()
    expect(screen.queryByRole("button", { name: "Refresh Tavily balances" })).toBeNull()
  })

  it("renders keyless, api_key, and oauth rows together and polls only pollable keys", async () => {
    const apiKeyRow = {
      key_id: "api-1",
      label: "dev-tavily",
      auth_mode: "api_key",
      oauth_connected: null,
      balance: { remaining: "983", native_unit: "CREDIT", observed_at: "2026-01-01T12:00:00Z" },
    }
    const keylessRow = {
      key_id: "keyless-1",
      label: "dev-tavily-keyless",
      auth_mode: "keyless",
      oauth_connected: null,
      balance: { remaining: "500", native_unit: "CREDIT", observed_at: "2026-01-01T12:00:00Z" },
    }
    const oauthRow = {
      key_id: "oauth-1",
      label: "oauth-connected",
      auth_mode: "oauth",
      oauth_connected: true,
      balance: { remaining: "10.00", native_unit: "usd", observed_at: "2026-01-01T12:00:00Z" },
    }
    const disconnectedOAuthRow = {
      key_id: "oauth-2",
      label: "oauth-disconnected",
      auth_mode: "oauth",
      oauth_connected: false,
      balance: null,
    }
    vi.mocked(requestJson)
      .mockResolvedValueOnce([apiKeyRow, keylessRow, oauthRow, disconnectedOAuthRow])
      .mockResolvedValueOnce({ status: "synced" })
      .mockResolvedValueOnce({ status: "synced" })
      .mockResolvedValueOnce([apiKeyRow, keylessRow, oauthRow, disconnectedOAuthRow])
    render(<KeyBalances providerId="tavily" providerName="Tavily" accountId="account" isAdmin refreshDashboard={refreshDashboard} />)
    const showAll = await screen.findByRole("button", { name: "Show 4 keys" })
    await userEvent.click(showAll)
    expect(screen.getByText("dev-tavily")).toBeInTheDocument()
    expect(screen.getByText("dev-tavily-keyless")).toBeInTheDocument()
    expect(screen.getByText("oauth-connected")).toBeInTheDocument()
    expect(screen.getByText("oauth-disconnected")).toBeInTheDocument()
    expect(screen.getByText(/983 credits left/)).toBeInTheDocument()
    expect(screen.getByText(/500 credits left/)).toBeInTheDocument()
    expect(screen.getByText(/\$10.00 left/)).toBeInTheDocument()

    await userEvent.click(screen.getByRole("button", { name: "Refresh Tavily balances" }))
    await waitFor(() => expect(refreshDashboard).toHaveBeenCalledOnce())
    expect(requestJson).toHaveBeenCalledWith("/api/v1/providers/tavily/limits/keys/api-1/sync", { method: "POST" })
    expect(requestJson).toHaveBeenCalledWith("/api/v1/providers/tavily/limits/keys/oauth-1/sync", { method: "POST" })
    expect(requestJson).not.toHaveBeenCalledWith("/api/v1/providers/tavily/limits/keys/keyless-1/sync", { method: "POST" })
    expect(requestJson).not.toHaveBeenCalledWith("/api/v1/providers/tavily/limits/keys/oauth-2/sync", { method: "POST" })
  })

  it("reports Updated (not 'does not report usage') when refreshing Parallel with an API key and connected balance key", async () => {
    const apiRow = { key_id: "par-api", label: "Parallel key", auth_mode: "api_key", oauth_connected: null, balance: null }
    const oauthRow = {
      key_id: "par-bal", label: "Parallel key balance", auth_mode: "oauth", oauth_connected: true,
      balance: { remaining: "5.00", native_unit: "usd", observed_at: "2026-01-01T12:00:00Z" },
    }
    vi.mocked(requestJson).mockImplementation((url: string) => {
      if (url === "/api/v1/providers/parallel/limits/keys") return Promise.resolve([apiRow, oauthRow])
      if (url.endsWith("/par-api/sync")) return Promise.resolve({ status: "skipped", reason: "no_usage_endpoint" })
      if (url.endsWith("/par-bal/sync")) return Promise.resolve({ status: "synced" })
      return Promise.resolve([])
    })
    show()
    await userEvent.click(await screen.findByRole("button", { name: "Refresh Parallel balances" }))
    await waitFor(() => expect(refreshDashboard).toHaveBeenCalledOnce())
    expect(screen.queryByText("This provider does not report usage")).toBeNull()
    expect(screen.getByText("Updated")).toBeInTheDocument()
  })

  it("reports Updated when an unpaired Parallel API key sits beside a paired one", async () => {
    const rows = [
      { key_id: "par-api", label: "Parallel key", auth_mode: "api_key", oauth_connected: null, balance: null },
      { key_id: "par-bal", label: "Parallel key balance", auth_mode: "oauth", oauth_connected: true, balance: null },
      { key_id: "dev-par", label: "dev-parallel", auth_mode: "api_key", oauth_connected: null, balance: null },
    ]
    vi.mocked(requestJson).mockImplementation((url: string) => {
      if (url === "/api/v1/providers/parallel/limits/keys") return Promise.resolve(rows)
      if (url.endsWith("/par-bal/sync")) return Promise.resolve({ status: "synced" })
      return Promise.resolve({ status: "skipped", reason: "no_usage_endpoint" })
    })
    show()
    await userEvent.click(await screen.findByRole("button", { name: "Refresh Parallel balances" }))
    await waitFor(() => expect(refreshDashboard).toHaveBeenCalledOnce())
    expect(screen.getByText("Updated")).toBeInTheDocument()
  })

  it("does not instruct users to Refresh on a keyless or non-refreshable key with no observedAt", async () => {
    vi.mocked(requestJson).mockResolvedValue([
      { key_id: "keyless-1", label: "dev-tavily-keyless", auth_mode: "keyless", oauth_connected: null, balance: null },
    ])
    render(
      <KeyBalancesRefreshScope.Provider value={false}>
        <KeyBalances providerId="tavily" providerName="Tavily" accountId="account" isAdmin refreshDashboard={refreshDashboard} />
      </KeyBalancesRefreshScope.Provider>
    )
    expect(await screen.findByText("dev-tavily-keyless")).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: /Refresh/i })).toBeNull()
    expect(screen.queryByTitle(/Refresh to read it from the provider/i)).toBeNull()
  })

  it.each([
    { name: "refreshable api_key", refreshable: true, key: { auth_mode: "api_key", oauth_connected: null }, hint: "Not checked yet. Refresh to read it from the provider" },
    { name: "non-refreshable api_key", refreshable: false, key: { auth_mode: "api_key", oauth_connected: null }, hint: "The provider has not reported a balance for this key yet" },
    { name: "connected OAuth", refreshable: true, key: { auth_mode: "oauth", oauth_connected: true }, hint: "Not checked yet. Refresh to read it from the provider" },
    { name: "disconnected OAuth", refreshable: true, key: { auth_mode: "oauth", oauth_connected: false }, hint: "Connect this key to read its balance" },
    { name: "keyless", refreshable: true, key: { auth_mode: "keyless", oauth_connected: null }, hint: "No balance yet. It updates from the provider's replies to calls" },
  ])("gives one matching hint on both cells for a $name key with no reading", async ({ refreshable, key: mode, hint }) => {
    vi.mocked(requestJson).mockResolvedValue([{ key_id: "k", label: "Key k", balance: null, ...mode }])
    render(
      <KeyBalancesRefreshScope.Provider value={refreshable}>
        <KeyBalances providerId="brave" providerName="Brave" accountId="account" isAdmin refreshDashboard={refreshDashboard} />
      </KeyBalancesRefreshScope.Provider>
    )
    expect(await screen.findByText("Key k")).toBeInTheDocument()
    const titled = [...document.querySelectorAll("[title]")].map((element) => element.getAttribute("title"))
    expect(titled).toEqual([hint, hint])
  })
})
