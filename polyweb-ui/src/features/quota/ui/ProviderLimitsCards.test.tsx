import { describe, expect, it, vi } from "vitest"
import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { installFetchStub, ok } from "@/test/fetchMock"
import { isManualQuotaEligible } from "../model/quotaEligibility"
import { manualEligibleProviders } from "../model/quotaRowModel"
import { ProviderLimitsCards } from "./ProviderLimitsCards"
import { ProviderUsageRow } from "./ProviderUsageRow"
import { providerCardView } from "../model/providerCardView"
import { KeyBalances } from "./KeyBalances"

vi.mock("../model/useManualQuota", () => ({
  useManualQuota: () => ({
    manual: null,
    estimate: null,
    save: () => Promise.resolve({}),
    remove: () => Promise.resolve({}),
  }),
}))

vi.mock("@/test/fetchMock", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/test/fetchMock")>()
  return { ...actual }
})

/**
 * UI7 Key balances table: one row group per reported provider with its own
 * figures, no invented rows for unreported providers, and no cards or bars.
 * Covers UI7-02 and UI7-05.
 */

function braveEntry() {
  return {
    provider: "brave",
    active_auth_mode: "keyed",
    auths: [
      {
        auth_mode: "keyed",
        transport_available: true,
        search: {
          provider: "brave",
          operation: "search",
          auth_mode: "keyed",
          supported: true,
          transport_available: true,
          native_pool_id: "brave:keyed:usd",
          rate: null,
          budget: null,
          conversion_profile: {
            native_usd_per_unit: "1",
            cost_basis: "priced_native_use",
            price_version: "v2026-09",
            source: "documented",
            estimated: false,
          },
          plan_name: "Brave Search",
          usage_url: null,
          version: 1,
        },
        fetch: {
          provider: "brave",
          operation: "fetch",
          auth_mode: "keyed",
          supported: false,
          transport_available: false,
          native_pool_id: null,
          rate: null,
          budget: null,
          conversion_profile: {
            native_usd_per_unit: null,
            cost_basis: "priced_native_use",
            price_version: "",
            source: "",
            estimated: false,
          },
          plan_name: null,
          usage_url: null,
          version: 1,
        },
        free_tiers: [],
        paid_tiers: [],
        unknown_tiers: [],
        tier_split_known: true,
        aggregate_pool: {
          pool_id: "brave:keyed:usd",
          provider: "brave",
          auth_mode: "keyed",
          native_unit: "USD",
          remaining: "4.500",
          allowance: "5.000",
          actual_spend_usd: null,
          source: "vendor_headers",
          confidence: "observed",
          reset_at: null,
          observed_at: null,
          version: 1,
          credential_generation: 1,
          next_sync_at: null,
          stale: false,
          manual_anchor: false,
        },
        usd_views: [
          {
            state: "finite",
            operation: "search",
            remaining_usd: "4.5",
            local_remaining_usd: null,
            request_cost_usd: "0.005",
            shared_pool_id: "brave:keyed:usd",
            possible_standard_calls: "900",
            price_version: "v2026-09",
            priced: true,
          },
        ],
        rate_progress: [],
        grants: null,
        detail: null,
      },
    ],
    documented_keyless_operations: [],
    version: 1,
    generated_at: "2026-09-06T10:05:00Z",
  }
}

function exaEntry() {
  const rate = (operation: "search" | "fetch", limit: string) => ({
    published: true,
    windows: [
      {
        bucket_id: `exa:keyed:${operation}:requests`,
        limit,
        window: "1s",
        scope: "team",
        unit: "requests",
        remaining: null,
        reset_at: null,
        source: "documented_team",
        confidence: "observed",
      },
    ],
  })
  const operationRecord = (operation: "search" | "fetch", limit: string) => ({
    provider: "exa",
    operation,
    auth_mode: "keyed",
    supported: true,
    transport_available: true,
    native_pool_id: "exa:keyed:usd",
    rate: rate(operation, limit),
    budget: {
      model: "usd",
      free_allowance: "10",
      allowance_unit: "USD",
      allowance_period: "month",
      cost_per_1k: operation === "search" ? "7" : "1",
      standard_native_cost: operation === "search" ? "0.007" : "0.001",
      usd_per_call: operation === "search" ? "0.007" : "0.001",
      on_exhausted: "http_402",
      usage_api: "https://exa.ai/docs/reference/team-management/get-api-key-usage",
      priced: true,
    },
    conversion_profile: {
      native_usd_per_unit: "1",
      cost_basis: "usd_native",
      price_version: "2026-09",
      source: "documented",
      estimated: false,
    },
    plan_name: "Free $10 monthly grant + bonus",
    usage_url: "https://dashboard.exa.ai/",
    version: 1,
  })
  return {
    provider: "exa",
    active_auth_mode: "keyed",
    auths: [
      {
        auth_mode: "keyed",
        transport_available: true,
        search: operationRecord("search", "10"),
        fetch: operationRecord("fetch", "100"),
        free_tiers: [],
        paid_tiers: [],
        unknown_tiers: [],
        tier_split_known: true,
        aggregate_pool: {
          pool_id: "exa:keyed:usd",
          provider: "exa",
          auth_mode: "keyed",
          native_unit: "USD",
          remaining: "4.500",
          allowance: "10.000",
          actual_spend_usd: "5.500",
          source: "local_ledger",
          confidence: "estimated",
          reset_at: "2026-11-01T00:00:00Z",
          observed_at: "2026-10-14T12:00:00Z",
          version: 1,
          credential_generation: 1,
          next_sync_at: null,
          stale: false,
          manual_anchor: false,
        },
        usd_views: [
          {
            state: "finite",
            operation: "search",
            remaining_usd: "4.5",
            local_remaining_usd: null,
            request_cost_usd: "0.007",
            shared_pool_id: "exa:keyed:usd",
            possible_standard_calls: "642.857142857142857",
            price_version: "2026-09",
            priced: true,
          },
          {
            state: "finite",
            operation: "fetch",
            remaining_usd: "4.5",
            local_remaining_usd: null,
            request_cost_usd: "0.001",
            shared_pool_id: "exa:keyed:usd",
            possible_standard_calls: "4500",
            price_version: "2026-09",
            priced: true,
          },
        ],
        rate_progress: [],
        grants: null,
        detail: {
          plan_name: "Free $10 monthly grant + bonus",
          native_unit: "USD",
          native_balance: "4.500",
          native_allowance: "10.000",
          usd_per_call: null,
          actual_spend_usd: null,
          reset_at: "2026-11-01T00:00:00Z",
          reset_rule: "monthly_first",
          usage_url: "https://dashboard.exa.ai/",
          source: "local_ledger",
          confidence: "estimated",
          last_sync_at: null,
          stale: false,
          price_version: "2026-09",
          balance_split_note: null,
          rate_windows: [],
          tier_split_known: true,
          aggregate_pool_id: "exa:keyed:usd",
        },
      },
    ],
    documented_keyless_operations: [],
    version: 1,
    generated_at: "2026-10-14T12:00:00Z",
  }
}

function exaEntryWithoutPoolBalance() {
  const entry = exaEntry()
  const auth = entry.auths[0]
  if (auth === undefined || auth.detail === null) throw new Error("Exa auth fixture is incomplete")
  return {
    ...entry,
    auths: [
      {
        ...auth,
        aggregate_pool: null,
        detail: {
          ...auth.detail,
          native_balance: null,
          native_allowance: null,
          aggregate_pool_id: null,
        },
      },
    ],
  }
}

function cellOf(row: HTMLElement, label: string): HTMLElement {
  const cell = row.querySelector(`td[data-label="${label}"]`)
  if (!(cell instanceof HTMLElement)) throw new Error(`Missing ${label} cell`)
  return cell
}

describe("Key balances Credit / Balance limit column", () => {
  it("states the balance allowance and grant caps apart from the rate ceiling", () => {
    const entry = braveEntry()
    const auth = entry.auths[0]
    if (auth === undefined) throw new Error("Missing auth fixture")
    auth.detail = { rate_windows: [{ bucket_id: "brave:1s", limit: "50", window: "1s", scope: "key", unit: "requests", remaining: null, reset_at: null, source: "docs", confidence: "documented" }] } as never
    auth.grants = { provider: "brave", auth_mode: "keyed", period: "month", version: 1, search_granted_usd: "3", search_consumed_usd: "0", search_reserved_usd: "0",
      fetch_granted_usd: "0", fetch_consumed_usd: "0", fetch_reserved_usd: "0" } as never
    render(<ProviderLimitsCards providers={[{ id: "brave", name: "Brave" }] as never} providerLimits={[entry] as never}
      usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()} manualEligible={new Set<string>()} />)
    const row = screen.getByRole("table", { name: "Key balances" }).querySelector("tbody tr") as HTMLElement
    const credit = cellOf(row, "Credit / Balance limit")
    expect(within(credit).getByText("$5.00")).toBeInTheDocument()
    expect(within(credit).getByText("Search grant $3.00/month")).toBeInTheDocument()
    expect(credit).not.toHaveTextContent(/req\//)
    expect(cellOf(row, "Rate limits")).toHaveTextContent("50 req/s")
    expect(cellOf(row, "Rate limits")).not.toHaveTextContent("$")
  })

  it("gives each same-rail key its own allowance while the rate ceiling spans the keys", async () => {
    const key = (id: string, allowance: string) => ({ key_id: id, label: id, auth_mode: "api_key", oauth_connected: null,
      balance: { remaining: "100", allowance, native_unit: "CREDIT", observed_at: "2026-09-06T10:05:00Z" } })
    installFetchStub((request) => request.url.includes("/limits/keys") ? ok([key("Prod key", "1000"), key("Dev key", "200")]) : ok([]))
    const entry = braveEntry()
    entry.auths[0]!.detail = { rate_windows: [{ bucket_id: "brave:1s", limit: "50", window: "1s", scope: "key", unit: "requests", remaining: null, reset_at: null, source: "docs", confidence: "documented" }] } as never
    render(<ProviderLimitsCards providers={[{ id: "brave", name: "Brave" }] as never} providerLimits={[entry] as never}
      usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()} manualEligible={new Set<string>()}
      renderKeyBalances={(providerId, providerName) => <KeyBalances providerId={providerId} providerName={providerName}
        accountId="account" isAdmin refreshDashboard={() => Promise.resolve()} />} />)
    const prod = (await screen.findByText("Prod key")).closest("tr") as HTMLElement
    const dev = screen.getByText("Dev key").closest("tr") as HTMLElement
    expect(cellOf(prod, "Credit / Balance limit")).toHaveTextContent("1,000 credits")
    expect(cellOf(dev, "Credit / Balance limit")).toHaveTextContent("200 credits")
    expect(cellOf(prod, "Credit / Balance limit")).toHaveAttribute("rowspan", "1")
    expect(cellOf(prod, "Rate limits")).toHaveAttribute("rowspan", "2")
    expect(cellOf(prod, "Rate limits")).toHaveTextContent("50 req/s")
    expect(dev.querySelector('td[data-label="Rate limits"]')).toBeNull()
    vi.unstubAllGlobals()
  })

  it("lists operator grants below the hour and day quota rows", () => {
    const bar = (bucket_id: string, window: "1h" | "1d") => ({ bucket_id, operation: "search", window, unit: "requests", remaining: "500", limit: "500",
      reset_at: null, source: "local_attempts", confidence: "observed", kind: "rate", stale: false, enforceable: true })
    const tinyfish = { ...braveEntry(), provider: "tinyfish", auths: [{ ...braveEntry().auths[0]!, aggregate_pool: null, usd_views: [],
      rate_progress: [bar("tf-s-h", "1h"), bar("tf-s-d", "1d")],
      grants: { provider: "tinyfish", auth_mode: "keyed", period: "month", version: 1, search_granted_usd: "4", search_consumed_usd: "1", search_reserved_usd: "0",
        fetch_granted_usd: "0", fetch_consumed_usd: "0", fetch_reserved_usd: "0" } }] }
    render(<ProviderLimitsCards providers={[{ id: "tinyfish", name: "Tinyfish" }] as never} providerLimits={[tinyfish] as never}
      usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()} manualEligible={new Set<string>()} />)
    const credit = cellOf(screen.getByRole("table", { name: "Key balances" }).querySelector("tbody tr") as HTMLElement, "Credit / Balance limit")
    expect(within(credit).getAllByRole("group")).toHaveLength(2)
    expect(within(credit).getByText("Search grant $4.00/month")).toBeInTheDocument()
    expect(credit).not.toHaveTextContent("Budget limit")
  })
})

describe("ProviderLimitsCards", () => {
  it("offers refresh for a connected OAuth provider with no balance yet", () => {
    const entry = braveEntry()
    const auth = entry.auths[0]
    if (auth === undefined) throw new Error("Missing auth fixture")
    auth.aggregate_pool.remaining = null as never
    auth.usd_views = []
    render(
      <ProviderLimitsCards
        providers={[{ id: "brave", name: "Brave" }] as never}
        providerLimits={[entry] as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set<string>()}
        refreshableProviders={new Set(["brave"])}
      />,
    )
    expect(screen.getByRole("button", { name: "Refresh limits for Brave" })).toBeInTheDocument()
  })

  it("shows an unpriced native balance and its refresh action in the compact list", () => {
    const entry = braveEntry()
    const auth = entry.auths[0]
    if (auth === undefined) throw new Error("Missing auth fixture")
    auth.aggregate_pool.native_unit = "CREDIT"
    auth.aggregate_pool.remaining = "1320"
    auth.aggregate_pool.source = "vendor_api"
    auth.search.conversion_profile.native_usd_per_unit = null as never
    auth.usd_views = []
    render(
      <ProviderLimitsCards
        providers={[{ id: "brave", name: "Brave" }] as never}
        providerLimits={[entry] as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set<string>()}
      />,
    )
    expect(screen.getByRole("table", { name: "Key balances" }).querySelector('td[data-label="Balance"]')).toHaveTextContent("1,320 credits left")
    expect(screen.queryByText("Provider balance not reported")).toBeNull()
    expect(screen.getByRole("button", { name: /refresh/i })).toBeInTheDocument()
  })

  it("renders the reported Brave balance in its table row with its own figures only (UI7-02, final-polish 3c)", () => {
    render(
      <ProviderLimitsCards
        providers={[{ id: "brave", name: "Brave" }, { id: "parallel", name: "Parallel" }] as never}
        providerLimits={[braveEntry()] as never}
        usdUsageTotals={[
          { provider: "brave", operation: "search", spend_usd: "0.005", attempt_count: 1, volume_count: 1 },
        ]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set(["brave"])}
      />,
    )
    expect(screen.queryByText("Allowance left")).toBeNull()
    expect(screen.queryByRole("article")).toBeNull()
    expect(screen.queryByRole("progressbar")).toBeNull()
    const balance = screen.getByRole("table", { name: "Key balances" }).querySelector('td[data-label="Balance"]') as HTMLElement
    // Dollars only: the remaining amount, the total, no percent and no "USD left" label.
    expect(balance).toHaveTextContent(/^\$4\.50 \/ \$5\.00$/)
    expect(within(balance).getByText("$4.50")).toHaveClass("tnum", "text-[var(--text-strong)]")
    expect(within(balance).getByText("/ $5.00")).toHaveClass("text-[var(--muted)]")
    expect(screen.queryByText("90%")).toBeNull()
    expect(screen.queryByText("USD left")).toBe(null)
    expect(screen.queryByText("USD use (priced)")).toBe(null)
    expect(screen.queryByText("Parallel")).toBe(null)
  })

  it("holds logo, name, source statement on hover, and actions in the provider row (CARD-3)", () => {
    render(
      <ProviderLimitsCards
        providers={[{ id: "brave", name: "Brave" }, { id: "parallel", name: "Parallel" }] as never}
        providerLimits={[braveEntry()] as never}
        usdUsageTotals={[
          { provider: "brave", operation: "search", spend_usd: "0.005", attempt_count: 1, volume_count: 1 },
        ]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set(["brave"])}
      />,
    )
    const row = screen.getByTestId("provider-logo-brave").closest("tr") as HTMLElement
    expect(within(row).getByText("Brave")).toBeInTheDocument()
    expect(within(row).getByRole("button", { name: "Credit details for Brave" })).toBeInTheDocument()
    expect(within(row).getByRole("button", { name: "Actions for Brave" })).toBeInTheDocument()
    const figure = within(row).getByText("$4.50").closest("[title]") as HTMLElement
    expect(figure.getAttribute("title")).toContain("Reported by provider")
    expect(within(row).queryByText("Reported by provider")).toBeNull()
  })

  it("shows an honest empty state with no invented card (UI7-05)", () => {
    render(
      <ProviderLimitsCards
        providers={[{ id: "brave", name: "Brave" }] as never}
        providerLimits={[]}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set<string>()}
      />,
    )
    expect(screen.getByText("No provider usage yet")).not.toBeNull()
    expect(screen.getByText("Add a system key to see usage")).not.toBeNull()
    expect(screen.queryByRole("progressbar")).toBe(null)
  })

  it("renders Exa's USD balance entry and Usd budget limit controls", async () => {
    const user = userEvent.setup()
    const exaProvider = { id: "exa", name: "Exa" }
    const estimatedQuota = {
      provider: "exa",
      remaining: "4.500",
      remainingPercent: "45",
      limit: "10.000",
      observed_at: "2026-10-14T12:00:00Z",
      source: "estimated",
      unitKind: "USD",
      displayUnit: "USD",
      resetAt: "2026-11-01T00:00:00Z",
      window: "monthly",
    }
    const manualEligible = manualEligibleProviders(
      [exaProvider as never],
      [estimatedQuota as never],
      isManualQuotaEligible,
    )
    render(
      <ProviderLimitsCards
        providers={[exaProvider] as never}
        providerLimits={[exaEntry()] as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={manualEligible}
        dashboardQuotas={[estimatedQuota] as never}
      />,
    )

    expect(within(screen.getByRole("table", { name: "Key balances" })).getByText("Exa")).not.toBeNull()
    expect(screen.getByTestId("provider-logo-exa")).not.toBeNull()
    expect(screen.queryByRole("button", { name: "Refresh limits for Exa" })).toBeNull()
    await user.click(screen.getByRole("button", { name: "Actions for Exa" }))
    expect(await screen.findByRole("button", { name: "Set balance" })).not.toBeNull()
    expect(screen.getByRole("button", { name: "Set budget" })).not.toBeNull()
    expect(screen.getByRole("button", { name: "View balance history" })).not.toBeNull()
    await user.keyboard("{Escape}")

    await user.click(screen.getByTestId("credit-info-exa"))
    expect(screen.getByText("Search rate limit")).not.toBeNull()
    expect(screen.getByText("Fetch rate limit")).not.toBeNull()
    expect(screen.getByText("10 requests per second")).not.toBeNull()
    expect(screen.getByText("100 requests per second")).not.toBeNull()
    expect(screen.getByText("Search cost (USD)")).not.toBeNull()
    expect(screen.getByText("Fetch cost (USD)")).not.toBeNull()
    expect(screen.getByText("$0.0070")).not.toBeNull()
    expect(screen.getByText("$0.0010")).not.toBeNull()
    await user.click(screen.getByTestId("credit-info-exa"))

    await user.click(screen.getByRole("button", { name: "Actions for Exa" }))
    await user.click(await screen.findByRole("button", { name: "Set balance" }))
    const allowance = screen.getByLabelText<HTMLInputElement>("Allowance (USD)")
    const remaining = screen.getByLabelText<HTMLInputElement>("Balance remaining (USD)")
    expect(allowance.value).toBe("10.000")
    expect(remaining.value).toBe("4.500")
    expect(allowance.disabled).toBe(false)
    expect(remaining.disabled).toBe(false)
    await user.clear(remaining)
    await user.type(remaining, "4.25")
    expect(remaining.value).toBe("4.25")

    await user.click(screen.getByTestId("manual-quota-cancel"))
    await user.click(screen.getByRole("button", { name: "Actions for Exa" }))
    await user.click(await screen.findByRole("button", { name: "Set budget" }))
    expect(screen.getByLabelText("Search budget (USD)")).not.toBeNull()
    expect(screen.getByLabelText("Fetch budget (USD)")).not.toBeNull()
  })

  it("uses Exa's declared USD unit without guessing a balance when its pool is empty", async () => {
    const user = userEvent.setup()
    const exaProvider = { id: "exa", name: "Exa" }
    render(
      <ProviderLimitsCards
        providers={[exaProvider] as never}
        providerLimits={[exaEntryWithoutPoolBalance()] as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set(["exa"])}
      />,
    )

    await user.click(screen.getByRole("button", { name: "Actions for Exa" }))
    await user.click(await screen.findByRole("button", { name: "Set balance" }))
    expect(screen.getByLabelText<HTMLInputElement>("Allowance (USD)").value).toBe("")
    expect(screen.getByLabelText<HTMLInputElement>("Balance remaining (USD)").value).toBe("")
  })
})

/**
 * FIX list: ProviderLimitsCards forwards the Tavily-only renderRateTier slot
 * to the card while credential/auth selection and OAuth composition stay
 * intact.
 */

describe("ProviderLimitsCards rate-tier slot (FIX)", () => {
  function tavilyEntry() {
    const profile = {
      native_usd_per_unit: "0.008",
      cost_basis: "paygo_reference",
      price_version: "paygo-reference",
      source: "documented",
      estimated: true,
    }
    const record = (operation: string, nativeCost: string) => ({
      provider: "tavily",
      operation,
      auth_mode: "keyed",
      supported: true,
      transport_available: true,
      native_pool_id: "tavily:keyed:credits",
      rate: null,
      budget: {
        model: "credits",
        free_allowance: "1000",
        allowance_unit: "Credits",
        allowance_period: "monthly",
        cost_per_1k: null,
        standard_native_cost: nativeCost,
        usd_per_call: "0.008",
        on_exhausted: "402",
        usage_api: "/usage",
        priced: true,
      },
      conversion_profile: profile,
      plan_name: "Tavily",
      usage_url: null,
      version: 2,
    })
    return {
      provider: "tavily",
      active_auth_mode: "keyed",
      auths: [
        {
          auth_mode: "keyed",
          transport_available: true,
          search: record("search", "1"),
          fetch: record("fetch", "0.2"),
          free_tiers: [],
          paid_tiers: [],
          unknown_tiers: [],
          tier_split_known: true,
          aggregate_pool: {
            pool_id: "tavily:keyed:credits",
            provider: "tavily",
            auth_mode: "keyed",
            native_unit: "CREDIT",
            remaining: "999",
            allowance: "1000",
            actual_spend_usd: null,
            source: "vendor_api",
            confidence: "observed",
            reset_at: "2026-10-01T00:00:00Z",
            observed_at: "2026-09-06T10:05:00Z",
            version: 2,
            credential_generation: 1,
            next_sync_at: null,
            stale: false,
            manual_anchor: false,
          },
          usd_views: [
            {
              state: "finite",
              operation: "search",
              remaining_usd: "7.992",
              local_remaining_usd: null,
              request_cost_usd: "0.008",
              shared_pool_id: "tavily:keyed:credits",
              possible_standard_calls: "999",
              price_version: "paygo-reference",
              priced: true,
            },
          ],
          rate_progress: [],
          grants: null,
          detail: null,
        },
      ],
      documented_keyless_operations: [],
      version: 2,
      generated_at: "2026-09-06T10:05:00Z",
    }
  }

  const tavilyKeys = (balance: unknown) => installFetchStub((request) => request.url.includes("/limits/keys")
    ? ok([{ key_id: "dev-tavily", label: "dev-tavily", auth_mode: "api_key", oauth_connected: null, balance }]) : ok([]))
  const renderTavily = (limits: unknown, catalog: Record<string, unknown> = {}) => render(
    <ProviderLimitsCards providers={[{ id: "tavily", name: "Tavily", hasKey: true, keyVaultStatus: "configured", ...catalog }] as never}
      providerLimits={[limits] as never} usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()}
      manualEligible={new Set<string>()} refreshableProviders={new Set(["tavily"])}
      renderKeyBalances={(providerId, providerName) => <KeyBalances providerId={providerId} providerName={providerName}
        accountId="account" isAdmin refreshDashboard={() => Promise.resolve()} />} />)
  const balanceTitle = (row: HTMLElement) => row.querySelector('td[data-label="Balance"] [title]')?.getAttribute("title") ?? ""

  it("keeps the provider notes on a single key whose balance is the provider total", async () => {
    tavilyKeys({ remaining: "999", allowance: "1000", native_unit: "CREDIT", source: "vendor_api", observed_at: "2026-09-06T10:05:00Z" })
    const limits = tavilyEntry()
    limits.auths[0]!.aggregate_pool.stale = true
    renderTavily(limits)
    const row = (await screen.findByText("dev-tavily")).closest("tr") as HTMLElement
    expect(row.querySelector('td[data-label="Provider"]')).not.toHaveTextContent("All keys")
    expect(row.querySelector('td[data-label="Balance"]')).toHaveTextContent("999 / 1,000 credits")
    expect(balanceTitle(row)).toContain("The last provider reading is out of date")
    vi.unstubAllGlobals()
  })

  it("drops the denominator of a key balance above its plan allowance", async () => {
    tavilyKeys({ remaining: "1200", allowance: "1000", native_unit: "CREDIT", source: "vendor_api", observed_at: "2026-09-06T10:05:00Z" })
    renderTavily(tavilyEntry())
    const row = (await screen.findByText("dev-tavily")).closest("tr") as HTMLElement
    const balance = row.querySelector('td[data-label="Balance"]') as HTMLElement
    expect(balance).toHaveTextContent("1,200 credits left")
    expect(balance).not.toHaveTextContent("/ 1,000")
    expect(balanceTitle(row)).toContain("Includes credits above the plan allowance")
    vi.unstubAllGlobals()
  })

  it("never labels a paid key Free tier on a keyless-active Tavily rail", async () => {
    tavilyKeys(null)
    const limits = tavilyEntry()
    const keyed = { ...limits.auths[0]!, aggregate_pool: null, usd_views: [] }
    const keyless = { ...keyed, auth_mode: "keyless" }
    renderTavily({ ...limits, active_auth_mode: "keyless", auths: [keyed, keyless] },
      { free: false, keylessCallCostUsd: { search: "0", fetch: "0" } })
    const row = (await screen.findByText("dev-tavily")).closest("tr") as HTMLElement
    expect(row.querySelector('td[data-label="Balance"]')).toHaveTextContent("Not checked")
    expect(row.querySelector('td[data-label="Balance"]')).not.toHaveTextContent("Free tier")
    vi.unstubAllGlobals()
  })

  const creditCell = async () => cellOf((await screen.findByText("dev-tavily")).closest("tr") as HTMLElement, "Credit / Balance limit")

  it("states operator grants once and never as a remaining Budget limit", async () => {
    tavilyKeys(null)
    const limits = tavilyEntry()
    limits.auths[0]!.grants = { provider: "tavily", auth_mode: "keyed", period: "month", version: 1, search_granted_usd: "5", search_consumed_usd: "2",
      search_reserved_usd: "0", fetch_granted_usd: "3", fetch_consumed_usd: "1", fetch_reserved_usd: "0" } as never
    renderTavily(limits)
    const credit = await creditCell()
    expect(within(credit).getByText("Search grant $5.00/month")).toBeInTheDocument()
    expect(within(credit).getByText("Fetch grant $3.00/month")).toBeInTheDocument()
    expect(credit).not.toHaveTextContent("Budget limit")
    vi.unstubAllGlobals()
  })

  it("keeps the plan allowance when the balance is above it", async () => {
    tavilyKeys(null)
    const limits = tavilyEntry()
    limits.auths[0]!.aggregate_pool.remaining = "1200"
    renderTavily(limits)
    expect(await creditCell()).toHaveTextContent("1,000 credits")
    vi.unstubAllGlobals()
  })

  it("states an allowance the rail reports without a remaining amount", async () => {
    tavilyKeys(null)
    const limits = tavilyEntry()
    const tier = { pool_id: "tavily:keyed:free", tier: "free", native_unit: "CREDIT", native_remaining: null, native_allowance: "1000", remaining_usd: null,
      allowance_usd: null, reset_rule: "monthly_first", reset_at: null, funding_mode: "recurring", source: "documented", confidence: "documented", transport_available: true, label: null }
    renderTavily({ ...limits, auths: [{ ...limits.auths[0]!, aggregate_pool: null, free_tiers: [tier] }] })
    expect(await creditCell()).toHaveTextContent("1,000 credits")
    vi.unstubAllGlobals()
  })

  it("reads a keyed row's allowance from its own rail when the keyless rail is active", async () => {
    tavilyKeys(null)
    const limits = tavilyEntry()
    const keyless = { ...limits.auths[0]!, auth_mode: "keyless", aggregate_pool: null, usd_views: [] }
    renderTavily({ ...limits, active_auth_mode: "keyless", auths: [limits.auths[0]!, keyless] })
    expect(await creditCell()).toHaveTextContent("1,000 credits")
    vi.unstubAllGlobals()
  })

  it("keeps keyed rail caps on spanned multi-key rows when keyless is active and hides caps on keyless fallback rows", async () => {
    installFetchStub((request) => request.url.includes("/limits/keys")
      ? ok([
        { key_id: "k1", label: "dev-key-1", auth_mode: "api_key", oauth_connected: null, balance: null },
        { key_id: "k2", label: "dev-key-2", auth_mode: "api_key", oauth_connected: null, balance: null },
      ])
      : ok([]))
    const limits = tavilyEntry()
    const keyless = { ...limits.auths[0]!, auth_mode: "keyless", aggregate_pool: null, usd_views: [] }
    renderTavily({ ...limits, active_auth_mode: "keyless", auths: [limits.auths[0]!, keyless] })
    const k1Row = (await screen.findByText("dev-key-1")).closest("tr") as HTMLElement
    expect(cellOf(k1Row, "Credit / Balance limit")).toHaveAttribute("rowspan", "2")
    expect(cellOf(k1Row, "Credit / Balance limit")).toHaveTextContent("1,000 credits")
    vi.unstubAllGlobals()
  })

  it("never leaks a keyed rail cap onto a keyless key row or renders non-positive allowances", async () => {
    installFetchStub((request) => request.url.includes("/limits/keys")
      ? ok([
        { key_id: "k-free", label: "dev-keyless", auth_mode: "keyless", oauth_connected: null, balance: null },
        { key_id: "k-zero", label: "dev-zero", auth_mode: "api_key", oauth_connected: null, balance: { remaining: "0", allowance: "0", native_unit: "CREDIT", source: "vendor_api", observed_at: "2026-09-06T10:05:00Z" } },
      ])
      : ok([]))
    renderTavily(tavilyEntry())
    const freeRow = (await screen.findByText("dev-keyless")).closest("tr") as HTMLElement
    const zeroRow = (await screen.findByText("dev-zero")).closest("tr") as HTMLElement
    expect(cellOf(freeRow, "Credit / Balance limit")).toHaveTextContent("Not published")
    expect(cellOf(zeroRow, "Credit / Balance limit")).toHaveTextContent("Not published")
    vi.unstubAllGlobals()
  })

  it("renders the tier slot inside the Tavily row only with OAuth intact", () => {
    const calls: string[] = []
    let confirmedKind = "missing"
    render(
      <ProviderLimitsCards
        providers={[{ id: "tavily", name: "Tavily" }, { id: "brave", name: "Brave" }] as never}
        providerLimits={[tavilyEntry(), braveEntry()] as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set<string>()}
        renderOAuthActions={({ providerId }) => (
          <button type="button" data-testid={"oauth-" + providerId}>
            Connect
          </button>
        )}
        renderRateTier={(args) => {
          calls.push(args.providerId)
          confirmedKind = typeof args.onConfirmed
          return <span data-testid="tier-slot">Tier</span>
        }}
      />,
    )
    expect([...new Set(calls)]).toEqual(["tavily"])
    expect(confirmedKind).toBe("function")
    const tavilyRow = screen.getByTestId("provider-logo-tavily").closest("tr") as HTMLElement
    expect(within(tavilyRow).getAllByTestId("tier-slot")).toHaveLength(1)
    const braveRow = screen.getByTestId("provider-logo-brave").closest("tr") as HTMLElement
    expect(within(braveRow).queryByTestId("tier-slot")).toBeNull()
    expect(screen.getByTestId("oauth-tavily")).not.toBeNull()
    expect(screen.getByTestId("oauth-brave")).not.toBeNull()
  })

  it("uses the Tavily backend mode for history when browser key status disagrees", async () => {
    const stub = installFetchStub(() => ok({ events: [], next_cursor: null }))
    const limits = tavilyEntry()
    const keyed = limits.auths[0]
    const keyless = { ...keyed, auth_mode: "keyless" as const }
    render(
      <ProviderLimitsCards
        providers={[
          {
            id: "tavily",
            name: "Tavily",
            hasKey: true,
            keyVaultStatus: "configured",
            capabilities: ["search", "fetch"],
          },
        ] as never}
        providerLimits={[
          { ...limits, active_auth_mode: "keyless", auths: [keyed, keyless] },
        ] as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set<string>()}
      />,
    )

    const user = userEvent.setup()
    await user.click(screen.getByRole("button", { name: "Actions for Tavily" }))
    await user.click(await screen.findByRole("button", { name: "View balance history" }))
    expect(await screen.findByRole("dialog", { name: "Tavily balance history" })).not.toBeNull()
    expect(stub.requestsTo(/limits\/history/).some(({ url }) => url.includes("auth_mode=keyless"))).toBe(true)
    vi.unstubAllGlobals()
  })
})

/**
 * Display order: every provider is one row group of the Key balances table,
 * sorted by name, whether it reports usage or not. Display-only: Settings
 * registry priority (dispatch order) is untouched.
 */
describe("ProviderLimitsCards display order", () => {
  function entryFor(providerId: string, remaining: string) {
    const entry = JSON.parse(JSON.stringify(braveEntry()).replaceAll("brave", providerId))
    entry.auths[0].aggregate_pool.remaining = remaining
    return entry
  }

  it("orders provider rows by name in one table with no cards", () => {
    const providers = [
      { id: "parallel", name: "Parallel" },
      { id: "exa", name: "Exa" },
      { id: "firecrawl", name: "Firecrawl" },
    ]
    const remaining: Record<string, string> = { parallel: "4.500", exa: "1.000", firecrawl: "3.000" }
    render(
      <ProviderLimitsCards
        providers={providers as never}
        providerLimits={providers.map((provider) => entryFor(provider.id, remaining[provider.id] ?? "0")) as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set<string>()}
      />,
    )

    expect(screen.queryByRole("article")).toBeNull()
    const visible = Array.from(screen.getByRole("table", { name: "Key balances" }).querySelectorAll('td[data-label="Provider"]'))
      .map((cell) => cell.textContent)
    expect(visible).toEqual(["Exa", "Firecrawl", "Parallel"])
  })

  it("collapses a provider that reports nothing into one compact row", () => {
    const empty = JSON.parse(JSON.stringify(braveEntry()))
    empty.auths[0].aggregate_pool = null
    empty.auths[0].usd_views = []
    empty.auths[0].rate_progress = []
    render(
      <ProviderLimitsCards
        providers={[{ id: "brave", name: "Brave" }] as never}
        providerLimits={[empty] as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set<string>()}
        renderOAuthActions={() => <button type="button">Connect</button>}
      />,
    )
    expect(screen.queryByRole("article")).toBeNull()
    const list = screen.getByRole("table", { name: "Key balances" })
    expect(list.textContent).toContain("Brave")
    expect(list.textContent).not.toContain("Provider balance not reported")
    expect(list.querySelector('td[data-label="Balance"]')).toHaveTextContent("Not set")
    expect(list.textContent).not.toContain("—")
    expect(screen.queryByRole("button", { name: "Refresh limits for Brave" })).toBeNull()
    expect(screen.getByRole("button", { name: "Actions for Brave" })).not.toBeNull()
    expect(screen.queryByRole("button", { name: "Connect" })).toBeNull()
  })

  it("puts bonus balances in the compact list without a denominator or progress bar", () => {
    render(
      <ProviderLimitsCards
        providers={[{ id: "brave", name: "Brave" }] as never}
        providerLimits={[entryFor("brave", "6.000")] as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set<string>()}
      />,
    )
    expect(screen.queryByRole("article")).toBeNull()
    expect(screen.getByRole("table").textContent).toContain("$6.00 left")
    expect(screen.queryByRole("progressbar")).toBeNull()
    expect(screen.getByTestId("provider-logo-brave")).toBeVisible()
  })
})


describe("Quotas review r4b", () => {
  it("places each key balance on its own row without assigning a provider balance to multiple keys", async () => {
    const key = (id: string, balance: unknown) => ({
      key_id: id, label: id, auth_mode: "api_key", oauth_connected: null, balance,
    })
    installFetchStub((request) => {
      if (request.url.includes("/limits/keys")) return ok([
        key("First key", { remaining: "4500", native_unit: "CREDIT", observed_at: "2026-01-01T12:00:00Z" }),
        key("Second key", null),
      ])
      return ok([])
    })
    const entry = braveEntry()
    entry.auths[0]!.aggregate_pool.manual_anchor = true
    entry.auths[0]!.usd_views = []
    render(<ProviderLimitsCards providers={[{ id: "brave", name: "Brave" }] as never}
      providerLimits={[entry] as never} usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()}
      manualEligible={new Set(["brave"])} refreshableProviders={new Set(["brave"])}
      renderKeyBalances={(providerId, providerName) => <KeyBalances providerId={providerId} providerName={providerName}
        accountId="account" isAdmin refreshDashboard={() => Promise.resolve()} />} />)
    const first = (await screen.findByText("First key")).closest("tr") as HTMLElement
    const second = screen.getByText("Second key").closest("tr") as HTMLElement
    expect(first.querySelector('td[data-label="Balance"]')).toHaveTextContent("4,500 credits left")
    expect(first.querySelector('td[data-label="Provider"]')).toHaveTextContent("All keys$4.50 / $5.00")
    expect(within(second).queryByText("Not refreshed yet")).toBeNull()
    expect(within(second).queryByText(/\$4\.50/)).toBeNull()
    expect(within(first).getByRole("button", { name: "Refresh Brave balances" })).toBeInTheDocument()
    vi.unstubAllGlobals()
  })
  it("does not attribute a provider-wide manual balance to a key", async () => {
    installFetchStub((request) => request.url.includes("/limits/keys")
      ? ok([{ key_id: "you-key", label: "You key", auth_mode: "api_key",
        oauth_connected: null, balance: null }]) : ok([]))
    const entry = braveEntry()
    entry.provider = "youcom"
    entry.auths[0]!.aggregate_pool.remaining = "100"
    entry.auths[0]!.aggregate_pool.manual_anchor = true
    entry.auths[0]!.usd_views = []
    render(<ProviderLimitsCards providers={[{ id: "youcom", name: "You.com" }] as never}
      providerLimits={[entry] as never} usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()}
      manualEligible={new Set(["youcom"])}
      renderKeyBalances={(providerId, providerName) => <KeyBalances providerId={providerId} providerName={providerName}
        accountId="account" isAdmin refreshDashboard={() => Promise.resolve()} />} />)
    const row = (await screen.findByText("You key")).closest("tr") as HTMLElement
    const balance = row.querySelector('td[data-label="Balance"]') as HTMLElement
    expect(balance).not.toHaveTextContent("$100.00")
    expect(balance).toHaveTextContent("Not checked")
    // The provider-wide figure stays visible, labelled for all keys, never as the key's own.
    expect(row.querySelector('td[data-label="Provider"]')).toHaveTextContent("All keys$100.00 left")
    vi.unstubAllGlobals()
  })
  it("includes stored keys even when the active rail is keyless", async () => {
    installFetchStub((request) => request.url.includes("/limits/keys") && request.url.includes("tinyfish")
      ? ok([{ key_id: "tiny-key", label: "Tinyfish key", auth_mode: "api_key",
        oauth_connected: null, balance: null }]) : ok([]))
    const entry = braveEntry()
    entry.provider = "tinyfish"
    entry.active_auth_mode = "keyless"
    entry.auths[0]!.auth_mode = "keyless"
    render(<ProviderLimitsCards providers={[{ id: "tinyfish", name: "Tinyfish" }] as never}
      providerLimits={[entry] as never} usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()}
      manualEligible={new Set()}
      renderKeyBalances={(providerId, providerName) => <KeyBalances providerId={providerId} providerName={providerName}
        accountId="account" isAdmin refreshDashboard={() => Promise.resolve()} />} />)
    const row = (await screen.findByText("Tinyfish key")).closest("tr") as HTMLElement
    expect(within(row).queryByText("—")).toBeNull()
    expect(within(cellOf(row, "Rate limits")).getByText("Not published")).toBeInTheDocument()
    vi.unstubAllGlobals()
  })
  it("uses catalog prices in the popover and hides budgets for free providers", async () => {
    const entry = { ...braveEntry(), provider: "keenable" }
    render(<ProviderLimitsCards providers={[{ id: "keenable", name: "Keenable", callCostUsd: { search: "0", fetch: "0" } }] as never}
      providerLimits={[entry] as never} usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()} manualEligible={new Set(["keenable"])} />)
    await userEvent.click(screen.getByRole("button", { name: "Credit details for Keenable" }))
    expect(screen.getByText("Search cost")).toBeInTheDocument()
    expect(screen.getAllByText("Free").length).toBeGreaterThan(0)
    expect(screen.queryByText("$0.005")).toBeNull()
    await userEvent.keyboard("{Escape}")
    // A free provider keeps its balance history in the row menu but never offers a budget.
    await userEvent.click(screen.getByRole("button", { name: "Actions for Keenable" }))
    expect(await screen.findByRole("button", { name: "View balance history" })).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Set budget" })).toBeNull()
    expect(screen.getAllByText("Free").length).toBeGreaterThan(0)
  })
  it("puts unreported providers in a single table without a Last refresh column or dashes", () => {
    const empty = { ...braveEntry(), auths: braveEntry().auths.map((auth) => ({ ...auth, aggregate_pool: null, usd_views: [], rate_progress: [] })) }
    render(<ProviderLimitsCards providers={[{ id: "brave", name: "Brave Search", free: true, callCostUsd: { search: 0 } }] as never} providerLimits={[empty] as never}
      usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()} manualEligible={new Set()} />)
    const table = screen.getByRole("table", { name: "Key balances" })
    expect(Array.from(table.querySelectorAll("th")).map((cell) => cell.textContent)).toEqual(["Provider", "Key", "Balance", "Credit / Balance limit", "Rate limits", "Provider controls"])
    expect(table.querySelector('td[data-label="Balance"]')).toHaveTextContent("Free tier")
    expect(table.textContent).not.toContain("—")
    const free = within(table).getByText("Free")
    const info = within(table).getByRole("button", { name: "Credit details for Brave Search" })
    expect(free.compareDocumentPosition(info) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })
})

it("keeps disconnected OAuth controls on their key row and fixes the balance dialog provider", async () => {
  installFetchStub((request) => request.url.includes("/limits/keys") ? ok([
    { key_id: "api", label: "dev-parallel", auth_mode: "api_key", oauth_connected: null, balance: null },
    { key_id: "oauth", label: "Capture OAuth", auth_mode: "oauth", oauth_connected: false, balance: null },
  ]) : ok([]))
  const entry = { ...braveEntry(), provider: "parallel" }
  render(<ProviderLimitsCards providers={[{ id: "parallel", name: "Parallel" }] as never}
    providerLimits={[entry] as never} usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()}
    manualEligible={new Set(["parallel"])}
    renderOAuthActions={() => <a href="/account/keys">Connect in Keys and pools</a>}
    renderKeyBalances={(providerId, providerName) => <KeyBalances providerId={providerId} providerName={providerName}
      accountId="account" isAdmin refreshDashboard={() => Promise.resolve()} />} />)
  const first = (await screen.findByText("dev-parallel")).closest("tr") as HTMLElement
  const oauth = screen.getByText("Capture OAuth").closest("tr") as HTMLElement
  expect(within(first).queryByText("Disconnected")).toBeNull()
  expect(within(first).queryByRole("link")).toBeNull()
  expect(within(oauth).getByText("Disconnected")).toBeInTheDocument()
  expect(within(screen.getByText("Capture OAuth").closest("td") as HTMLElement).getByText("Disconnected")).toBeInTheDocument()
  expect(within(oauth).getByRole("link", { name: "Connect in Keys and pools" })).toHaveAttribute("href", "/account/keys")
  expect(within(oauth).queryByRole("button", { name: "Actions for Parallel" })).toBeNull()
  await userEvent.click(within(first).getByRole("button", { name: "Actions for Parallel" }))
  await userEvent.click(await screen.findByRole("button", { name: "Set balance" }))
  const dialog = await screen.findByRole("dialog", { name: "Parallel balance" })
  expect(within(dialog).queryByRole("combobox", { name: "Provider" })).toBeNull()
  expect(within(dialog).getAllByText("$")).toHaveLength(2)
  expect(within(dialog).getByRole("button", { name: "Choose billing start" })).toBeInTheDocument()
  expect(within(dialog).getByRole("button", { name: "Choose billing end" })).toBeInTheDocument()
  expect(within(dialog).getByRole("button", { name: "Save balance" })).toBeEnabled()
  vi.unstubAllGlobals()
})

it("renders a keyless row in the Key balances table without per-row actions", async () => {
  installFetchStub((request) => request.url.includes("/limits/keys") ? ok([
    {
      key_id: "api-1",
      label: "dev-tavily",
      auth_mode: "api_key",
      oauth_connected: null,
      balance: { remaining: "999", native_unit: "CREDIT", observed_at: "2026-01-01T12:00:00Z" },
    },
    {
      key_id: "keyless-1",
      label: "dev-tavily-keyless",
      auth_mode: "keyless",
      oauth_connected: null,
      balance: { remaining: "983", native_unit: "CREDIT", observed_at: "2026-01-01T12:00:00Z" },
    },
  ]) : ok([]))
  const entry = { ...braveEntry(), provider: "tavily" }
  entry.auths[0]!.aggregate_pool.manual_anchor = true
  entry.auths[0]!.usd_views = []
  render(<ProviderLimitsCards providers={[{ id: "tavily", name: "Tavily" }] as never}
    providerLimits={[entry] as never} usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()}
    manualEligible={new Set(["tavily"])} refreshableProviders={new Set(["tavily"])}
    renderOAuthActions={() => <a href="/account/keys">Connect in Keys and pools</a>}
    renderKeyBalances={(providerId, providerName) => <KeyBalances providerId={providerId} providerName={providerName}
      accountId="account" isAdmin refreshDashboard={() => Promise.resolve()} />} />)
  const apiRow = (await screen.findByText("dev-tavily")).closest("tr") as HTMLElement
  const keylessRow = screen.getByText("dev-tavily-keyless").closest("tr") as HTMLElement
  expect(apiRow.querySelector('td[data-label="Balance"]')).toHaveTextContent("999 credits left")
  expect(within(apiRow).getByRole("button", { name: "Refresh Tavily balances" })).toBeInTheDocument()
  expect(within(apiRow).getByRole("button", { name: "Actions for Tavily" })).toBeInTheDocument()
  expect(keylessRow.querySelector('td[data-label="Balance"]')).toHaveTextContent("983 credits left")
  expect(within(keylessRow).queryByRole("button")).toBeNull()
  expect(within(keylessRow).queryByRole("link")).toBeNull()
  expect(within(keylessRow).queryByText("Disconnected")).toBeNull()
  expect(within(keylessRow).queryByRole("alert")).toBeNull()
  vi.unstubAllGlobals()
})

it("keeps Key balances rows readable without a fixed wide actions cell or clipping wrapper", async () => {
  installFetchStub((request) => {
    if (request.url.includes("/limits/keys/tiny-1/sync")) return ok({ status: "synced" })
    if (request.url.includes("/limits/keys")) return ok([
      { key_id: "tiny-1", label: "dev-tinyfish", auth_mode: "api_key", oauth_connected: null,
        balance: { remaining: "997", native_unit: "CREDIT", observed_at: "2026-01-01T12:00:00Z" } },
    ])
    return ok([])
  })
  const entry = { ...braveEntry(), provider: "tinyfish" }
  entry.auths[0]!.usd_views = []
  render(<ProviderLimitsCards providers={[{ id: "tinyfish", name: "Tinyfish", free: true }] as never}
    providerLimits={[entry] as never} usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()}
    manualEligible={new Set()} refreshableProviders={new Set(["tinyfish"])}
    renderKeyBalances={(providerId, providerName) => <KeyBalances providerId={providerId} providerName={providerName}
      accountId="account" isAdmin refreshDashboard={() => Promise.resolve()} />} />)
  const table = screen.getByRole("table", { name: "Key balances" })
  const wrapper = table.parentElement as HTMLElement
  expect(wrapper).toHaveClass("relative", "min-w-0", "overflow-x-auto")
  expect(wrapper).not.toHaveClass("overflow-hidden")
  expect(table.className).toContain("max-xl:[&>thead>tr>th:not(:first-child):not(.fs-cell-actions)]:px-1")
  expect(table.className).toContain("max-xl:[&>tbody>tr>td:not(.fs-cell-strong):not(.fs-cell-actions)]:px-1")
  expect(table.className).toContain("md:max-xl:text-[11px]")
  const creditHeader = within(table).getByRole("columnheader", { name: "Credit / Balance limit" })
  expect(creditHeader).toHaveClass("md:max-xl:whitespace-normal", "md:max-xl:leading-tight")
  const row = (await screen.findByText("dev-tinyfish")).closest("tr") as HTMLElement
  const cells = Array.from(row.querySelectorAll("td"))
  expect(cells[0]).toHaveClass("whitespace-nowrap", "md:w-px")
  expect(cells[0]).not.toHaveClass("w-px")
  expect(cells[1]).not.toHaveClass("whitespace-nowrap")
  expect(cells[1]).not.toHaveClass("xl:whitespace-nowrap")
  expect(cells.map((cell) => cell.dataset.label)).toEqual(["Provider", "Key", "Balance", "Credit / Balance limit", "Rate limits", undefined])
  expect(cells[5]).toHaveClass("fs-cell-actions")
  expect(cells[5]).not.toHaveClass("min-w-80")
  const refresh = within(row).getByRole("button", { name: "Refresh Tinyfish balances" })
  expect(refresh).toHaveClass("max-xl:px-1.5", "max-xl:text-[11px]")
  const statusSlot = refresh.previousElementSibling as HTMLElement
  expect(statusSlot).toHaveClass("min-w-16", "shrink-0", "whitespace-nowrap", "text-right", "max-xl:row-start-2")
  expect(statusSlot).not.toHaveClass("w-16", "truncate")
  expect(statusSlot).toBeEmptyDOMElement()
  const actionChildrenBefore = Array.from(refresh.parentElement?.children ?? [])
  expect(actionChildrenBefore).toHaveLength(3)
  await userEvent.click(refresh)
  const updated = await within(row).findByRole("status")
  expect(updated).toHaveTextContent("Updated")
  expect(updated.parentElement).toBe(statusSlot)
  expect(Array.from(refresh.parentElement?.children ?? [])).toHaveLength(3)
  vi.unstubAllGlobals()
})

describe("Key balances Limits column, keyless rows, and rate-tier slot", () => {
  it("renders Keenable keyless row, Tinyfish 3-window percentages without bars, and Exa split ceilings", async () => {
    installFetchStub(() => ok([]))
    const mkBar = (bucket_id: string, operation: "search" | "fetch", window: "1h" | "1d", unit: "requests" | "urls", remaining: string, limit: string) => ({
      bucket_id, operation, window, unit, remaining, limit, reset_at: "2026-10-01T00:00:00Z",
      source: "local_attempts", confidence: "observed", kind: "rate", stale: false, enforceable: true,
    })
    const keenable = {
      ...braveEntry(), provider: "keenable", active_auth_mode: "keyless",
      auths: [{
        ...braveEntry().auths[0]!, auth_mode: "keyless", aggregate_pool: null, usd_views: [],
        fetch: { ...braveEntry().auths[0]!.search, operation: "fetch", supported: true, transport_available: true },
        rate_progress: [
          mkBar("keenable:keyless:search", "search", "1h", "requests", "1000.000", "1000"),
          mkBar("keenable:keyless:fetch", "fetch", "1h", "requests", "950.000", "1000"),
        ],
      }],
    }
    const tinyfish = {
      ...braveEntry(), provider: "tinyfish",
      auths: [{
        ...braveEntry().auths[0]!, aggregate_pool: null, usd_views: [],
        fetch: { ...braveEntry().auths[0]!.search, operation: "fetch", supported: true, transport_available: true },
        rate_progress: [
          mkBar("tf-s-h", "search", "1h", "requests", "500", "500"),
          mkBar("tf-s-d", "search", "1d", "requests", "12000", "12000"),
          mkBar("tf-f-d", "fetch", "1d", "urls", "1000", "1000"),
        ],
      }],
    }
    render(
      <ProviderLimitsCards
        providers={[
          { id: "keenable", name: "Keenable", free: true, keyless: true, keylessCallCostUsd: { search: "0", fetch: "0" } },
          { id: "tinyfish", name: "Tinyfish", free: true },
          { id: "exa", name: "Exa" },
        ] as never}
        providerLimits={[keenable, tinyfish, exaEntry()] as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set(["exa"])}
        renderKeyBalances={(id, name) => <KeyBalances providerId={id} providerName={name} accountId="a" isAdmin refreshDashboard={() => Promise.resolve()} />}
      />,
    )
    const table = screen.getByRole("table", { name: "Key balances" })
    expect(within(table).queryByRole("progressbar")).toBeNull()
    const kRow = (await within(table).findByText("No key needed")).closest("tr") as HTMLElement
    expect(within(kRow).getByText("Free")).toBeInTheDocument()
    // Rate windows show a label and a toned percent; exact counts and resets live in the hover text and name.
    const kSearch = within(kRow).getByRole("group", { name: /^Keenable search hourly requests remaining: 1,000\/1,000 req\/hr left/ })
    expect(kSearch).toHaveTextContent("Search · hour100%")
    expect(kSearch.getAttribute("title")).toMatch(/^1,000\/1,000 req\/hr left · Observed · Resets /)
    const kFetch = within(kRow).getByRole("group", { name: /^Keenable fetch hourly requests remaining: 950\/1,000 req\/hr left/ })
    expect(within(kFetch).getByText("95%")).toHaveClass("text-[var(--status-healthy)]")
    expect(within(kRow).queryByText("1,000/1,000 req/hr left")).toBeNull()
    const tfRow = within(table).getByText("Tinyfish").closest("tr") as HTMLElement
    expect(within(tfRow).getAllByRole("group").map((group) => group.textContent)).toEqual(["Search · hour100%", "Search · day100%", "Fetch · day100%"])
    expect(within(tfRow).getByRole("group", { name: /Tinyfish search daily requests remaining: 12,000\/12,000 req\/day left/ })).toBeInTheDocument()
    expect(within(tfRow).getByRole("group", { name: /Tinyfish fetch daily URLs remaining: 1,000\/1,000 URLs\/day left/ })).toBeInTheDocument()
    // Hour and day quota rows sit in the Credit / Balance limit column; the Rate limits column keeps ceilings only.
    expect(within(cellOf(tfRow, "Credit / Balance limit")).getAllByRole("group")).toHaveLength(3)
    expect(within(cellOf(tfRow, "Rate limits")).queryByRole("group")).toBeNull()
    expect(within(cellOf(kRow, "Credit / Balance limit")).getAllByRole("group")).toHaveLength(2)
    expect(within(cellOf(kRow, "Rate limits")).queryByRole("group")).toBeNull()
    const exaRow = within(table).getByText("Exa").closest("tr") as HTMLElement
    expect(within(cellOf(exaRow, "Rate limits")).getByText("Search 10 req/s")).toBeInTheDocument()
    expect(within(cellOf(exaRow, "Rate limits")).getByText("Fetch 100 req/s")).toBeInTheDocument()
    expect(cellOf(exaRow, "Credit / Balance limit")).not.toHaveTextContent(/req\//)
    expect(within(exaRow).queryByRole("group")).toBeNull()
    vi.unstubAllGlobals()
  })

  it("renders the Tavily rate-tier slot once on mixed keyed+keyless rows and keeps keyless quiet after confirm", async () => {
    const user = userEvent.setup()
    installFetchStub((req) => req.url.includes("/limits/keys") ? ok([
      { key_id: "k1", label: "dev-tavily", auth_mode: "api_key", oauth_connected: null, balance: null },
      { key_id: "k2", label: "prod-tavily", auth_mode: "api_key", oauth_connected: null, balance: null },
      { key_id: "k3", label: "dev-tavily-keyless", auth_mode: "keyless", oauth_connected: null, balance: null },
    ]) : ok([]))
    const base = braveEntry()
    const keyedAuth = {
      ...base.auths[0]!, aggregate_pool: null, usd_views: [],
      detail: {
        plan_name: "Tavily", native_unit: "CREDIT", native_balance: null, native_allowance: null,
        usd_per_call: null, actual_spend_usd: null, reset_at: null, reset_rule: "unknown", usage_url: null,
        source: "vendor_api", confidence: "observed", last_sync_at: null, stale: false, price_version: "v2",
        balance_split_note: null, tier_split_known: true, aggregate_pool_id: null,
        rate_windows: [{ bucket_id: "tavily:1m", limit: "100", window: "1m", scope: "key", unit: "requests", remaining: "95", reset_at: null, source: "local", confidence: "observed" }],
      },
    }
    const keylessAuth = { ...keyedAuth, auth_mode: "keyless" as const, detail: { ...keyedAuth.detail, rate_windows: [] } }
    const tavily = { ...base, provider: "tavily", active_auth_mode: "keyless" as const, auths: [keyedAuth, keylessAuth] }
    const view = providerCardView({ providerId: "tavily", limits: tavily as never, usageTotals: [], latestQuota: undefined })!
    const tierKeyedCalls: boolean[] = []
    render(
      <table><tbody>
        <ProviderUsageRow
          providerId="tavily" providerName="Tavily" limits={tavily as never} view={view}
          refreshDashboard={() => Promise.resolve()} manualEligible={false}
          keyBalances={<KeyBalances providerId="tavily" providerName="Tavily" accountId="a" isAdmin refreshDashboard={() => Promise.resolve()} />}
          renderRateTier={({ keyed, onConfirmed }) => {
            tierKeyedCalls.push(keyed)
            return <button type="button" onClick={() => onConfirmed("prod")}>Switch to Prod</button>
          }}
        />
      </tbody></table>,
    )
    const devRow = (await screen.findByText("dev-tavily")).closest("tr") as HTMLElement
    const prodRow = screen.getByText("prod-tavily").closest("tr") as HTMLElement
    const keylessRow = screen.getByText("dev-tavily-keyless").closest("tr") as HTMLElement
    expect(tierKeyedCalls.every(Boolean)).toBe(true)
    expect(screen.getAllByRole("button", { name: "Switch to Prod" })).toHaveLength(1)
    expect(within(devRow).getByText("95/100 req/min")).toBeInTheDocument()
    expect(within(prodRow).getByText("95/100 req/min")).toBeInTheDocument()
    expect(within(keylessRow).queryByText(/req\/min/)).toBeNull()
    await user.click(screen.getByRole("button", { name: "Switch to Prod" }))
    expect(within(devRow).getByText("1,000 req/min")).toBeInTheDocument()
    expect(within(prodRow).getByText("1,000 req/min")).toBeInTheDocument()
    expect(within(keylessRow).queryByText(/req\/min/)).toBeNull()
    expect(within(keylessRow).queryByText("—")).toBeNull()
    expect(within(keylessRow).getByText("Rate-limited")).toBeInTheDocument()
    expect(within(cellOf(keylessRow, "Rate limits")).getByText("Not published")).toBeInTheDocument()
    expect(within(cellOf(keylessRow, "Credit / Balance limit")).getByText("Not published")).toBeInTheDocument()
    expect(cellOf(devRow, "Rate limits")).toContainElement(screen.getByRole("button", { name: "Switch to Prod" }))
    vi.unstubAllGlobals()
  })

  it("resolves Keenable Set balance unit to requests on a mixed keyless-active rail even when providerUnits is passed", async () => {
    const user = userEvent.setup()
    installFetchStub((req) => req.url.includes("/limits/keys") ? ok([
      { key_id: "k-keyed", label: "dev-keenable", auth_mode: "api_key", oauth_connected: null, balance: null },
      { key_id: "k-keyless", label: "dev-keenable-keyless", auth_mode: "keyless", oauth_connected: null, balance: null },
    ]) : ok([]))
    const base = braveEntry()
    const keyedAuth = {
      ...base.auths[0]!, auth_mode: "keyed" as const, aggregate_pool: null, usd_views: [],
      detail: {
        plan_name: "Monthly free requests", native_unit: "REQUEST", native_balance: null, native_allowance: "100000",
        usd_per_call: "0.004", actual_spend_usd: null, reset_at: null, reset_rule: "monthly_first", usage_url: null,
        source: "local_ledger", confidence: "estimated", last_sync_at: null, stale: false, price_version: "v1",
        balance_split_note: null, tier_split_known: true, aggregate_pool_id: null, rate_windows: [],
      },
    }
    const keylessAuth = { ...keyedAuth, auth_mode: "keyless" as const, detail: { ...keyedAuth.detail, native_unit: null, native_allowance: null } }
    const keenable = { ...base, provider: "keenable", active_auth_mode: "keyless" as const, auths: [keylessAuth, keyedAuth] }
    render(
      <ProviderLimitsCards
        providers={[{ id: "keenable", name: "Keenable", free: true, keyless: true }] as never}
        providerLimits={[keenable] as never} usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set(["keenable"])}
        renderKeyBalances={(id, name) => <KeyBalances providerId={id} providerName={name} accountId="a" isAdmin refreshDashboard={() => Promise.resolve()} />}
      />,
    )
    await user.click(await screen.findByRole("button", { name: "Set balance for dev-keenable" }))
    const dialog = await screen.findByRole("dialog", { name: "Keenable balance" })
    expect(within(dialog).getByLabelText("Allowance (requests)")).toBeInTheDocument()
    expect(within(dialog).getByLabelText("Balance remaining (requests)")).toBeInTheDocument()
    expect(within(dialog).queryByText(/\(units\)/)).toBeNull()
    vi.unstubAllGlobals()
  })
})

describe("Key balances details popover on a mixed rail", () => {
  it("lists the keyless rate windows the table shows when the keyed rail is active", async () => {
    installFetchStub((req) => req.url.includes("/limits/keys") ? ok([
      { key_id: "k-keyed", label: "dev-keenable", auth_mode: "api_key", oauth_connected: null, balance: null },
      { key_id: "k-keyless", label: "dev-keenable-keyless", auth_mode: "keyless", oauth_connected: null, balance: null },
    ]) : ok([]))
    const bar = (operation: "search" | "fetch", remaining: string) => ({
      bucket_id: `keenable:keyless:${operation}`, operation, window: "1h", unit: "requests", remaining, limit: "1000",
      reset_at: "2026-10-01T00:00:00Z", source: "local_attempts", confidence: "observed", kind: "rate", stale: false, enforceable: true,
    })
    const base = braveEntry()
    const keyedAuth = { ...base.auths[0]!, aggregate_pool: null, usd_views: [], rate_progress: [] }
    const keylessAuth = {
      ...keyedAuth, auth_mode: "keyless",
      fetch: { ...keyedAuth.search, operation: "fetch", supported: true, transport_available: true },
      rate_progress: [bar("search", "1000.000"), bar("fetch", "950.000")],
    }
    const keenable = { ...base, provider: "keenable", active_auth_mode: "keyed", auths: [keyedAuth, keylessAuth] }
    render(
      <ProviderLimitsCards
        providers={[{ id: "keenable", name: "Keenable", free: true, keyless: true }] as never}
        providerLimits={[keenable] as never} usdUsageTotals={[]} refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set(["keenable"])}
        renderKeyBalances={(id, name) => <KeyBalances providerId={id} providerName={name} accountId="a" isAdmin refreshDashboard={() => Promise.resolve()} />}
      />,
    )
    const keylessRow = (await screen.findByText("dev-keenable-keyless")).closest("tr") as HTMLElement
    expect(within(keylessRow).getByRole("group", { name: /^Keenable fetch hourly requests remaining: 950\/1,000/ })).toBeInTheDocument()
    expect(keylessRow.querySelector('td[data-label="Balance"]')).toHaveTextContent("Free tier")
    await userEvent.click(screen.getByRole("button", { name: "Credit details for Keenable" }))
    expect(await screen.findByText("1,000 of 1,000 requests left this hour")).toBeInTheDocument()
    expect(screen.getByText("950 of 1,000 requests left this hour")).toBeInTheDocument()
    expect(screen.getAllByText(/^Resets /).length).toBeGreaterThan(0)
    vi.unstubAllGlobals()
  })
})

describe("ScrapeCreators team-shared quota display", () => {
  function scrapecreatorsEntry() {
    const base = braveEntry()
    const auth = base.auths[0]!
    return {
      ...base,
      provider: "scrapecreators",
      auths: [
        {
          ...auth,
          search: {
            ...auth.search,
            provider: "scrapecreators",
            native_pool_id: "scrapecreators:keyed:credit",
            conversion_profile: {
              native_usd_per_unit: "0.00188",
              cost_basis: "paygo_reference",
              price_version: "2026-04-freelance",
              source: "documented",
              estimated: true,
            },
            plan_name: "Prepaid credits",
          },
          fetch: {
            ...auth.search,
            provider: "scrapecreators",
            operation: "fetch",
            supported: true,
            transport_available: true,
            native_pool_id: "scrapecreators:keyed:credit",
            conversion_profile: {
              native_usd_per_unit: "0.00188",
              cost_basis: "paygo_reference",
              price_version: "2026-04-freelance",
              source: "documented",
              estimated: true,
            },
          },
          aggregate_pool: {
            ...auth.aggregate_pool,
            pool_id: "scrapecreators:keyed:credit",
            provider: "scrapecreators",
            native_unit: "CREDIT",
            remaining: "25000",
            allowance: null,
            source: "vendor_api",
            confidence: "authoritative",
            observed_at: "2026-09-06T10:05:00Z",
            stale: false,
          },
          usd_views: [],
        },
      ],
    }
  }

  it("renders one shared team balance, separate per-key status, allocations, stale tag, and deduplicated refresh", async () => {
    const stub = installFetchStub((req) => {
      if (req.url.includes("/limits/keys") && req.method === "GET") {
        return ok([
          {
            key_id: "sc-primary",
            label: "SC Primary",
            auth_mode: "api_key",
            oauth_connected: null,
            team_pool_id: "team-alpha",
            team_pool_label: "Team Alpha",
            key_status: "active",
            allocations: [
              {
                project_id: "proj-1",
                project_name: "Alpha",
                pool_label: "Alpha SC",
                budget_limit_usd: "20.00",
                budget_used_usd: "5.50",
                budget_remaining_usd: "14.50",
                budget_period: "month",
                rate_limit: 60,
                rate_window_seconds: 60,
              },
            ],
            balance: {
              pool_id: "team-alpha",
              remaining: "25000",
              allowance: null,
              native_unit: "CREDIT",
              source: "vendor_api",
              observed_at: "2026-09-06T10:05:00Z",
              stale: true,
            },
          },
          {
            key_id: "sc-capped",
            label: "SC Capped",
            auth_mode: "api_key",
            oauth_connected: null,
            team_pool_id: "team-alpha",
            team_pool_label: "Team Alpha",
            key_status: "key_limit_exceeded",
            allocations: [],
            balance: {
              pool_id: "team-alpha",
              remaining: "25000",
              allowance: null,
              native_unit: "CREDIT",
              source: "vendor_api",
              observed_at: "2026-09-06T10:05:00Z",
              stale: true,
            },
          },
          {
            key_id: "sc-unsynced",
            label: "SC Beta Unsynced",
            auth_mode: "api_key",
            oauth_connected: null,
            team_pool_id: "team-beta",
            team_pool_label: "Team Beta",
            key_status: "active",
            allocations: [],
            balance: null,
          },
        ])
      }
      if (req.url.includes("/sync") && req.method === "POST") {
        return ok({ status: "synced" })
      }
      return ok([])
    })

    render(
      <ProviderLimitsCards
        providers={[{ id: "scrapecreators", name: "ScrapeCreators", hasKey: true, keyVaultStatus: "configured" }] as never}
        providerLimits={[scrapecreatorsEntry()] as never}
        usdUsageTotals={[]}
        refreshDashboard={() => Promise.resolve()}
        manualEligible={new Set<string>()}
        refreshableProviders={new Set(["scrapecreators"])}
        renderKeyBalances={(id, name) => (
          <KeyBalances providerId={id} providerName={name} accountId="account" isAdmin refreshDashboard={() => Promise.resolve()} />
        )}
      />,
    )

    const primaryRow = (await screen.findByText("SC Primary")).closest("tr") as HTMLElement
    const cappedRow = screen.getByText("SC Capped").closest("tr") as HTMLElement
    const unsyncedRow = screen.getByText("SC Beta Unsynced").closest("tr") as HTMLElement

    // One shared team Balance cell spans both Team Alpha keys with Stale indicator
    const sharedBalance = cellOf(primaryRow, "Balance")
    expect(sharedBalance).toHaveAttribute("rowspan", "2")
    expect(sharedBalance).toHaveTextContent("25,000 credits left")
    expect(sharedBalance).toHaveTextContent("Stale")
    expect(sharedBalance).toHaveTextContent("Team Alpha")
    expect(cappedRow.querySelector('td[data-label="Balance"]')).toBeNull()

    // Separate per-key status badges: capped key shows Key limit reached while sibling stays Active
    expect(within(primaryRow).getByText("Active")).toBeInTheDocument()
    expect(within(cappedRow).getByText("Key limit reached")).toBeInTheDocument()

    // Project allocation and remaining local USD budget render on the key row
    expect(cellOf(primaryRow, "Credit / Balance limit")).toHaveTextContent("Alpha")
    expect(cellOf(primaryRow, "Credit / Balance limit")).toHaveTextContent("$14.50")
    expect(cellOf(primaryRow, "Credit / Balance limit")).toHaveTextContent("$20.00")

    // Unsynced team shows Not synced (never Out of credits)
    expect(cellOf(unsyncedRow, "Balance")).toHaveTextContent("Not synced")
    expect(cellOf(unsyncedRow, "Balance")).not.toHaveTextContent("Out of credits")

    // Refresh deduplicates per team: 1 sync for Team Alpha + 1 sync for Team Beta (2 total, not 3)
    const user = userEvent.setup()
    await user.click(screen.getByRole("button", { name: "Refresh ScrapeCreators balances" }))
    const syncUrls = stub.requests.filter((r) => r.method === "POST" && r.url.endsWith("/sync")).map((r) => r.url)
    expect(syncUrls).toEqual([
      "/api/v1/providers/scrapecreators/limits/keys/sc-primary/sync",
      "/api/v1/providers/scrapecreators/limits/keys/sc-unsynced/sync",
    ])
    vi.unstubAllGlobals()
  })
})
