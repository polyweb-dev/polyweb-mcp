import { describe, expect, it, afterEach, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter, Route, Routes, useLocation } from "react-router"
import { ProjectScopeContext } from "@/domains/projects/state/context"
import { PROJECT_ALPHA_ID, projectScopeValue } from "@/test/accessFixtures"
import { mapTraceDetail, mapTraceList } from "@/domains/activity"
import type { TraceSummary } from "@/domains/activity"
import { ActivityList } from "./ActivityList"
import { ActivityPage } from "./ActivityPage"
import { formatDateTime } from "@/shared/lib/formatTime"
import { deferred, err, installFetchStub, ok } from "@/test/fetchMock"
import {
  AGGREGATED_TRACE_ID,
  ERROR_TRACE_ID,
  SUCCESS_TRACE_ID,
  aggregatedTraceDetailFixture,
  traceDetailFixture,
  traceListFixture,
  traceSummaryFixture,
} from "@/test/fixtures/activity"

const TRACES = `/api/v1/projects/${PROJECT_ALPHA_ID}/traces`
const TRACE_LIST_RE = /^\/api\/v1\/projects\/[^/]+\/traces(\?|$)/
const TRACE_DETAIL_RE = /^\/api\/v1\/projects\/[^/]+\/traces\//

function LocationProbe() {
  const location = useLocation()
  return <p data-testid="location-probe">{`${location.pathname}${location.search}`}</p>
}

/** Render the Activity page of the alpha project at one query string. */
function renderActivityPage(search = "") {
  return render(
    <MemoryRouter initialEntries={[`/p/${PROJECT_ALPHA_ID}/activity${search}`]}>
      <ProjectScopeContext.Provider value={projectScopeValue()}>
        <Routes>
          <Route path="/p/:projectId/activity" element={<ActivityPage />} />
        </Routes>
        <LocationProbe />
      </ProjectScopeContext.Provider>
    </MemoryRouter>
  )
}

/**
 * The Activity list is a scannable, payload-free table: eight headers ending
 * in Actions, one shared "View details" chevron button per row, and
 * never the query or result URLs in the list document. An aggregated fanout
 * row discloses one nested provider attempt per recorded call. Page-level
 * loading, error, empty, and filter states live in ActivityPage and are locked
 * in below.
 */
function summaries(): TraceSummary[] {
  return mapTraceList(traceListFixture())
}

/**
 * One latency cell in the shared format: `3,381 ms` (thousands separator and
 * a space before the unit), also accepting the older `3381ms`.
 */
function ms(value: number): RegExp {
  return new RegExp(`^${value.toLocaleString("en-US").replace(",", ",?")} ?ms$`)
}

function listProps(overrides = {}) {
  return {
    summaries: summaries(),
    expandedTraceId: null,
    detailsById: {},
    onSelect: vi.fn(),
    onToggleProviders: vi.fn(),
    onInspect: vi.fn(),
    onRetry: vi.fn(),
    ...overrides,
  }
}

describe("ActivityList", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it("renders nine visible headers ending in Actions", () => {
    render(<ActivityList {...listProps()} />)

    const headers = screen.getAllByRole("columnheader")
    expect(headers.map((header) => header.textContent)).toEqual([
      "Time",
      "Operation",
      "Provider",
      "Initiated by",
      "Status",
      "Charge",
      "Latency",
      "Results",
      "Actions",
    ])
  })

  it("renders one payload-free row per trace before expansion", () => {
    render(<ActivityList {...listProps()} />)

    const rows = screen.getAllByRole("row")
    // Header row plus one row per trace (aggregated + search + fetch).
    expect(rows).toHaveLength(4)
    const body = document.body.textContent ?? ""
    expect(body).not.toContain("What is the latest financial news?")
    expect(body).not.toContain("distributed consensus algorithms")
    expect(body).not.toContain("https://docs.polyweb.dev/consensus")
    expect(body).not.toContain("https://docs.polyweb.dev/getting-started")
    expect(body).not.toContain("Raft, Paxos")
  })

  it("renders one shared icon button per row instead of repeated text buttons", () => {
    render(<ActivityList {...listProps()} />)

    const buttons = screen.getAllByRole("button", { name: "View details" })
    expect(buttons).toHaveLength(3)
    for (const button of buttons) {
      expect(button.tagName.toLowerCase()).toBe("button")
      expect(button).toHaveAttribute("data-slot", "button")
      // The chevron carries the name; no visible "View details" text repeats per row.
      expect(button.textContent?.trim()).toBe("")
    }
  })

  it("renders on the shared fs-table instead of the table primitive", () => {
    render(<ActivityList {...listProps()} />)

    const table = screen.getByRole("table", { name: "Activity" })
    expect(table).toHaveClass("fs-table")
    expect(document.querySelector('[data-slot="table"]')).toBeNull()
  })

  it("shows latency and result counts without inventing values", () => {
    render(<ActivityList {...listProps()} />)

    expect(screen.getByText(ms(3381))).toBeInTheDocument()
    expect(screen.getByText(ms(248))).toBeInTheDocument()
    expect(screen.getByText(ms(512))).toBeInTheDocument()
    expect(screen.getByText("6")).toBeInTheDocument()
    expect(screen.getByText("2")).toBeInTheDocument()
  })

  it("shows relative times with the exact timestamp on hover", () => {
    const now = Date.now()
    const startedAt = new Date(now - 86_400_000).toISOString()
    render(<ActivityList {...listProps({ summaries: [{ ...summaries()[0]!, startedAt }] })} />)

    expect(screen.getByText("1 d ago")).toHaveAttribute("title", formatDateTime(startedAt))
  })

  it("labels the aggregated row All providers with an accessible expander", () => {
    const onToggleProviders = vi.fn()
    render(<ActivityList {...listProps({ onToggleProviders })} />)

    expect(screen.getByText("All providers")).toBeInTheDocument()
    const expander = screen.getByRole("button", {
      name: /Show provider responses for/,
    })
    expect(expander).toHaveAttribute("aria-expanded", "false")
    expect(expander).toHaveAttribute("aria-controls", `trace-providers-${AGGREGATED_TRACE_ID}`)
  })

  it("toggles provider expansion through the chevron with aria state", async () => {
    const user = userEvent.setup()
    const onToggleProviders = vi.fn()
    render(<ActivityList {...listProps({ onToggleProviders })} />)

    await user.click(
      screen.getByRole("button", { name: /Show provider responses for/ })
    )
    expect(onToggleProviders).toHaveBeenCalledTimes(1)
    expect(onToggleProviders).toHaveBeenCalledWith(AGGREGATED_TRACE_ID)
  })

  it("renders nested provider rows with status, latency, count, and View details", () => {
    const detail = mapTraceDetail(aggregatedTraceDetailFixture())
    render(
      <ActivityList
        {...listProps({
          expandedTraceId: AGGREGATED_TRACE_ID,
          detailsById: {
            [AGGREGATED_TRACE_ID]: { status: "ready", detail, error: null },
          },
        })}
      />
    )

    // R6 unifies the action text: 3 parent rows plus 7 nested provider rows.
    expect(screen.getAllByRole("button", { name: "View details" })).toHaveLength(10)
    const inspectButtons = [2025, 3223, 1450, 1780, 2050, 2310, 830].map(
      (latency) => within(screen.getByText(ms(latency)).closest("tr")!).getByRole("button", { name: "View details" })
    )
    expect(inspectButtons).toHaveLength(7)
    // Nested rows align under the eight shared headers: the gutter and
    // Response lead, Provider names the attempt, Initiated by stays empty
    // (attempts carry no actor), then Status/Latency/Results/Actions.
    // The gutter and empty Initiated-by cells are aria-hidden, so include
    // hidden cells to count the full eight-column row.
    const headers = screen.getAllByRole("columnheader").map((header) => header.textContent)
    expect(headers).toEqual([
      "Time",
      "Operation",
      "Provider",
      "Initiated by",
      "Status",
      "Charge",
      "Latency",
      "Results",
      "Actions",
    ])
    // Scope by the attempt latency: the parent list has other Keenable rows.
    const keenableRow = screen.getByText(ms(2025)).closest("tr")!
    const keenableCells = within(keenableRow).getAllByRole("cell", { hidden: true })
    expect(keenableCells).toHaveLength(9)
    expect(keenableCells[1]).toHaveTextContent("Response")
    expect(keenableCells[2]).toHaveTextContent("Keenable")
    expect(keenableCells[3]?.textContent).toBe("")
    expect(keenableCells[3]).toHaveAttribute("aria-hidden", "true")
    expect(keenableCells[4]).toHaveTextContent("Success")
    expect(keenableCells[5]?.textContent).toBe("")
    expect(keenableCells[6]).toHaveTextContent(ms(2025))
    expect(keenableCells[7]).toHaveTextContent("3")
    expect(
      within(keenableCells[8]!).getByRole("button", { name: "View details" })
    ).toBeInTheDocument()
    const tavilyRow = screen.getByText(ms(3223)).closest("tr")!
    const tavilyCells = within(tavilyRow).getAllByRole("cell", { hidden: true })
    expect(tavilyCells).toHaveLength(9)
    expect(tavilyCells[2]).toHaveTextContent("Tavily")
    expect(tavilyCells[3]?.textContent).toBe("")
    expect(tavilyCells[4]).toHaveTextContent("Success")
    expect(tavilyCells[6]).toHaveTextContent(ms(3223))
    // Every nested attempt leaves Initiated by empty instead of repeating an actor.
    for (const latency of [2025, 3223, 1450, 1780, 2050, 2310, 830]) {
      const cells = within(screen.getByText(ms(latency)).closest("tr")!).getAllByRole("cell", {
        hidden: true,
      })
      expect(cells).toHaveLength(9)
      expect(cells[3]?.textContent).toBe("")
      expect(cells[3]?.textContent).not.toContain("—")
    }
  })

  it("passes the trace id and provider span id when View details is clicked", async () => {
    const user = userEvent.setup()
    const onInspect = vi.fn()
    const detail = mapTraceDetail(aggregatedTraceDetailFixture())
    render(
      <ActivityList
        {...listProps({
          expandedTraceId: AGGREGATED_TRACE_ID,
          detailsById: {
            [AGGREGATED_TRACE_ID]: { status: "ready", detail, error: null },
          },
          onInspect,
        })}
      />
    )

    const keenableRow = screen.getByText(ms(2025)).closest("tr")!
    await user.click(within(keenableRow).getByRole("button", { name: "View details" }))

    expect(onInspect).toHaveBeenCalledTimes(1)
    expect(onInspect).toHaveBeenCalledWith(AGGREGATED_TRACE_ID, "a100000000000003")
  })

  it("shows loading, error with retry, and empty-attempt states in the child panel", async () => {
    const user = userEvent.setup()
    const onRetry = vi.fn()
    const { rerender } = render(
      <ActivityList
        {...listProps({ expandedTraceId: AGGREGATED_TRACE_ID, onRetry })}
      />
    )
    expect(screen.getByRole("status")).toHaveTextContent(/loading provider responses/i)
    const loadingCell = screen.getByRole("status").closest("td")!
    expect(loadingCell).toHaveAttribute("colspan", "9")
    expect(within(loadingCell.closest("tr")!).getAllByRole("cell")).toHaveLength(1)

    rerender(
      <ActivityList
        {...listProps({
          expandedTraceId: AGGREGATED_TRACE_ID,
          detailsById: {
            [AGGREGATED_TRACE_ID]: { status: "error", detail: null, error: "boom" },
          },
          onRetry,
        })}
      />
    )
    const alert = screen.getByRole("alert")
    expect(alert).toHaveTextContent(/provider responses unavailable/i)
    const errorCell = alert.closest("td")!
    expect(errorCell).toHaveAttribute("colspan", "9")
    expect(within(errorCell.closest("tr")!).getAllByRole("cell")).toHaveLength(1)
    // The retry control lives inside the same spanning panel row.
    expect(within(errorCell).getByRole("button", { name: "Retry" })).toBeInTheDocument()
    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(onRetry).toHaveBeenCalledTimes(1)
  })

  it("marks unnamed provider attempts instead of guessing", () => {
    const detail = mapTraceDetail(
      aggregatedTraceDetailFixture({ provider: "aggregated" })
    )
    // Strip response results AND direct span identity so no evidence names the providers.
    const stripped = {
      ...detail,
      stages: detail.stages.map((stage) =>
        stage.name === "polyweb.provider"
          ? { ...stage, providerId: null, events: [] }
          : stage
      ),
    }
    render(
      <ActivityList
        {...listProps({
          expandedTraceId: AGGREGATED_TRACE_ID,
          detailsById: {
            [AGGREGATED_TRACE_ID]: { status: "ready", detail: stripped, error: null },
          },
        })}
      />
    )

    expect(screen.getByText("Provider attempt 1")).toBeInTheDocument()
    expect(screen.getAllByText("Name not recorded")).toHaveLength(7)
  })

  it("notifies the parent with the trace id when View details is clicked", async () => {
    const user = userEvent.setup()
    const onSelect = vi.fn()
    render(<ActivityList {...listProps({ onSelect })} />)

    const buttons = screen.getAllByRole("button", { name: "View details" })
    expect(buttons).toHaveLength(3)
    await user.click(buttons[0]!)

    expect(onSelect).toHaveBeenCalledTimes(1)
    expect(onSelect).toHaveBeenCalledWith(AGGREGATED_TRACE_ID)
  })

  it("reaches View details by keyboard alone", async () => {
    const user = userEvent.setup()
    const onSelect = vi.fn()
    render(<ActivityList {...listProps({ onSelect })} />)

    const firstButton = screen.getAllByRole("button", { name: "View details" })[0]!
    firstButton.focus()
    expect(firstButton).toHaveFocus()
    await user.keyboard("{Enter}")

    expect(onSelect).toHaveBeenCalledWith(AGGREGATED_TRACE_ID)
  })

  it("selects the trace when its row is clicked (convenience target)", async () => {
    const user = userEvent.setup()
    const onSelect = vi.fn()
    render(<ActivityList {...listProps({ onSelect })} />)

    const rows = screen.getAllByRole("row")
    await user.click(rows[1]!)

    expect(onSelect).toHaveBeenCalledTimes(1)
    expect(onSelect).toHaveBeenCalledWith(AGGREGATED_TRACE_ID)
  })

  it("selects once when the View details button is clicked inside its row", async () => {
    const user = userEvent.setup()
    const onSelect = vi.fn()
    render(<ActivityList {...listProps({ onSelect })} />)

    await user.click(screen.getAllByRole("button", { name: "View details" })[2]!)

    expect(onSelect).toHaveBeenCalledTimes(1)
    expect(onSelect).toHaveBeenCalledWith(ERROR_TRACE_ID)
  })

  it("shows provider, error reason, and billing status on error and billed rows without routing subtitles or bare RuntimeError", () => {
    const rows = mapTraceList({
      items: [
        traceSummaryFixture({
          trace_id: "a".repeat(32),
          provider: "firecrawl",
          outcome: "error",
          result_count: 0,
          billed: false,
          cost_usd: "0",
          routing: { mode: "require", providers: ["firecrawl"], fallback: false },
          error: { type: "quota_exhausted", message: "Firecrawl quota or credits exhausted (HTTP 402)" },
        }),
        traceSummaryFixture({
          trace_id: "b".repeat(32),
          provider: "brave",
          outcome: "success",
          result_count: 5,
          billed: true,
          cost_usd: "0.0050",
          routing: { mode: "auto", providers: [], fallback: true },
        }),
        traceSummaryFixture({
          trace_id: "c".repeat(32),
          provider: "tavily",
          outcome: "error",
          result_count: null,
          billed: true,
          cost_usd: null,
          error: { type: "RuntimeError", message: "RuntimeError" },
        }),
        traceSummaryFixture({
          trace_id: "d".repeat(32),
          provider: "exa",
          outcome: "error",
          result_count: null,
          billed: null,
          cost_usd: null,
          error: { type: "http_error", message: "Exa upstream request failed (HTTP 502)" },
        }),
      ],
      generated_at: "2026-09-29T09:25:00.000000Z",
    })
    const { container } = render(<ActivityList {...listProps({ summaries: rows })} />)

    const tableRows = screen.getAllByRole("row").slice(1)
    expect(tableRows[0]).toHaveTextContent("Firecrawl")
    // Routing mode lives in Trace detail only; the list cell keeps the provider alone.
    expect(tableRows[0]).not.toHaveTextContent("Require")
    expect(tableRows[0]).not.toHaveTextContent("no fallback")
    expect(tableRows[0]).toHaveTextContent("Out of provider credits")
    expect(tableRows[0]).not.toHaveTextContent("quota_exhausted")
    expect(within(tableRows[0]!).getByText("$0")).toHaveClass("text-[var(--text-strong)]")
    expect(within(tableRows[0]!).getByText("Unbilled")).toHaveClass("text-[var(--text)]")

    expect(tableRows[1]).toHaveTextContent("Brave Search")
    expect(tableRows[1]).not.toHaveTextContent("Auto")
    expect(tableRows[1]).toHaveTextContent("$0.005")

    expect(tableRows[2]).toHaveTextContent("Tavily")
    expect(tableRows[2]).toHaveTextContent("Billed")
    expect(tableRows[2]).toHaveTextContent("The request failed")

    const uncertainCharge = within(tableRows[3]!).getAllByRole("cell")[5]!
    expect(within(uncertainCharge).getByText("Billing uncertain")).toHaveClass("sr-only")
    expect(within(uncertainCharge).getByText("—")).toHaveAttribute("aria-hidden", "true")
    expect(container.textContent).not.toContain("RuntimeError")
  })
})

/**
 * TASK-000063 initiated-by attribution: visible human names in the correct
 * actor context, key-distinct API-key rows, and quiet legacy rows without
 * renaming any project content.
 */
describe("ActivityList actor identity", () => {
  const HUMAN_TRACE_ID = "1".repeat(32)
  const KEY_TRACE_ID = "2".repeat(32)
  const LEGACY_TRACE_ID = "3".repeat(32)
  const UNNAMED_TRACE_ID = "4".repeat(32)
  const DELETED_KEY_TRACE_ID = "5".repeat(32)

  function summariesOf(items: Record<string, unknown>[]): TraceSummary[] {
    return mapTraceList({ items, generated_at: "2026-09-29T09:25:00.000000Z" })
  }

  function actorSummaries(): TraceSummary[] {
    return summariesOf([
      traceSummaryFixture({
        trace_id: HUMAN_TRACE_ID,
        first_name: "Ada",
        last_name: "Lovelace",
        username: "ada",
        // An older backend may still send an email; it must never be rendered.
        email: "ada@example.com",
      }),
      traceSummaryFixture({
        trace_id: KEY_TRACE_ID,
        actor_type: "project_api_key",
        api_key_name: "test-key",
        api_key_prefix: "pw_live_ab12",
        username: "ada",
        first_name: "Ada",
        last_name: "Lovelace",
        email: "ada@example.com",
      }),
      traceSummaryFixture({ trace_id: LEGACY_TRACE_ID }),
    ])
  }

  function actorCells() {
    const rows = screen.getAllByRole("row").slice(1)
    return rows.map((row) => within(row).getAllByRole("cell")[3]!)
  }

  it("shows each actor name in the Initiated by cell of its own row", () => {
    render(<ActivityList {...listProps({ summaries: actorSummaries() })} />)

    expect(screen.getAllByRole("columnheader")[3]).toHaveTextContent("Initiated by")
    const [humanCell, keyCell, legacyCell] = actorCells()
    expect(humanCell).toHaveTextContent("Ada Lovelace")
    expect(keyCell).toHaveTextContent("test-key")
    // The legacy row has no name to show, so its actor context stays an em dash.
    expect(legacyCell).toHaveTextContent("—")
    expect(screen.getByText("Ada Lovelace")).not.toBe(screen.getByText("test-key"))
  })

  it("shows the API key name with a muted `API key · prefix` line, prefix in monospace", () => {
    render(<ActivityList {...listProps({ summaries: actorSummaries() })} />)

    const [, keyCell] = actorCells()
    expect(within(keyCell!).getByText("test-key")).toBeInTheDocument()
    expect(keyCell).toHaveTextContent("test-key")
    expect(keyCell).toHaveTextContent("API key · pw_live_ab12")
    const prefix = within(keyCell!).getByText("pw_live_ab12")
    expect(prefix).toHaveClass("font-mono")
    expect(prefix.parentElement).toHaveClass("text-[var(--muted)]")
  })

  it("falls back to the plain API key label when the key no longer exists", () => {
    const summaries = summariesOf([
      traceSummaryFixture({
        trace_id: DELETED_KEY_TRACE_ID,
        actor_type: "project_api_key",
        api_key_name: null,
        api_key_prefix: null,
      }),
    ])
    render(<ActivityList {...listProps({ summaries })} />)

    const [cell] = actorCells()
    expect(cell).toHaveTextContent(/^API key$/)
  })

  it("decodes older API-key payloads without the new fields as the plain API key label", () => {
    const summaries = summariesOf([
      traceSummaryFixture({ trace_id: DELETED_KEY_TRACE_ID, actor_type: "project_api_key" }),
    ])
    render(<ActivityList {...listProps({ summaries })} />)

    expect(actorCells()[0]).toHaveTextContent(/^API key$/)
  })

  it("keeps API-key rows key-identified when stray human profile values arrive", () => {
    render(<ActivityList {...listProps({ summaries: actorSummaries() })} />)

    const keyRow = screen.getByText("test-key").closest("tr")!
    expect(keyRow?.textContent).not.toContain("Ada Lovelace")
    expect(keyRow?.textContent).not.toContain("ada@example.com")
  })

  it("never renders an email, even when the payload still carries one", () => {
    const { container } = render(<ActivityList {...listProps({ summaries: actorSummaries() })} />)

    expect(container.textContent).not.toContain("ada@example.com")
    expect(container.innerHTML).not.toContain("ada@example.com")
  })

  it("never renders an actor name as the provider name", () => {
    render(<ActivityList {...listProps({ summaries: actorSummaries() })} />)

    // Keenable is the provider of each fixture row, so every named actor cell
    // must sit beside - not inside - its row's provider cell.
    for (const name of ["Ada Lovelace", "test-key"]) {
      const row = screen.getByText(name).closest("tr")!
      const cells = within(row).getAllByRole("cell")
      expect(cells[2]).toHaveTextContent("Keenable")
      expect(cells[2]?.textContent).not.toContain(name)
      expect(cells[3]).toHaveTextContent(name)
      expect(cells[3]?.textContent).not.toContain("Keenable")
    }
  })

  it("keeps legacy missing payload rows quiet without naming a project", () => {
    render(<ActivityList {...listProps({ summaries: actorSummaries() })} />)

    const rows = screen.getAllByRole("row").slice(1)
    const legacyRow = rows[2]!
    expect(legacyRow.textContent).not.toContain("Ada Lovelace")
    expect(legacyRow.textContent).not.toContain("API key")
    expect(legacyRow.textContent).not.toContain("Alpha")
  })

  it("labels username-only humans with the username in the actor cell", () => {
    const summaries = summariesOf([
      traceSummaryFixture({
        trace_id: HUMAN_TRACE_ID,
        actor_type: "human",
        username: "ada",
        email: "ada@example.com",
      }),
    ])
    render(<ActivityList {...listProps({ summaries })} />)

    expect(screen.getByText("ada")).toBeInTheDocument()
    expect(actorCells()[0]?.textContent).not.toContain("@")
  })

  it("shows Unknown user, never the email, for a human without a name or username", () => {
    const summaries = summariesOf([
      traceSummaryFixture({
        trace_id: UNNAMED_TRACE_ID,
        actor_type: "human",
        email: "ghost@example.com",
      }),
      traceSummaryFixture({ trace_id: HUMAN_TRACE_ID, actor_type: "human" }),
    ])
    render(<ActivityList {...listProps({ summaries })} />)

    const [first, second] = actorCells()
    expect(first).toHaveTextContent(/^Unknown user$/)
    expect(second).toHaveTextContent(/^Unknown user$/)
    expect(screen.queryByText(/ghost@example\.com/)).not.toBeInTheDocument()
  })

  it("shows You for nameless self, keeps named self unchanged, and shows Unknown user for nameless other", () => {
    const SELF_ID = "11111111-1111-4111-8111-111111111111"
    const OTHER_ID = "22222222-2222-4222-8222-222222222222"
    const summaries = summariesOf([
      traceSummaryFixture({
        trace_id: UNNAMED_TRACE_ID,
        actor_type: "human",
        actor_id: SELF_ID,
        email: "self@example.com",
      }),
      traceSummaryFixture({
        trace_id: HUMAN_TRACE_ID,
        actor_type: "human",
        actor_id: SELF_ID,
        username: "admin1",
        email: "admin1@example.com",
      }),
      traceSummaryFixture({
        trace_id: "9".repeat(32),
        actor_type: "human",
        actor_id: OTHER_ID,
        email: "other@example.com",
      }),
    ])
    const { container } = render(<ActivityList {...listProps({ summaries, accountId: SELF_ID })} />)

    const [namelessSelf, namedSelf, namelessOther] = actorCells()
    expect(namelessSelf).toHaveTextContent(/^You$/)
    expect(namedSelf).toHaveTextContent(/^admin1$/)
    expect(namelessOther).toHaveTextContent(/^Unknown user$/)
    expect(container.innerHTML).not.toContain("@example.com")
  })

  it("shows two same-name humans by name only, with no email to tell them apart", () => {
    const summaries = summariesOf([
      traceSummaryFixture({
        trace_id: "7".repeat(32),
        first_name: "Ada",
        last_name: "Lovelace",
        email: "ada-one@example.com",
      }),
      traceSummaryFixture({
        trace_id: "8".repeat(32),
        first_name: "Ada",
        last_name: "Lovelace",
        email: "ada-two@example.com",
      }),
    ])
    const { container } = render(<ActivityList {...listProps({ summaries })} />)

    expect(screen.getAllByText("Ada Lovelace")).toHaveLength(2)
    for (const cell of actorCells()) {
      expect(cell).toHaveTextContent(/^Ada Lovelace$/)
      expect(within(cell).getByText("Ada Lovelace")).toHaveAttribute("title", "Ada Lovelace")
    }
    expect(container.innerHTML).not.toContain("@example.com")
  })
})

/** Page-level list states: loading, error, empty, and the operation filter. */
describe("ActivityPage list states", () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  function stubActivity(listPayload: unknown = traceListFixture()) {
    return installFetchStub((req) => {
      if (req.method === "GET" && TRACE_DETAIL_RE.test(req.url)) {
        const traceId = decodeURIComponent(req.url.split("/").pop() ?? "")
        if (traceId === AGGREGATED_TRACE_ID) return ok(aggregatedTraceDetailFixture())
        return ok(traceDetailFixture())
      }
      if (req.method === "GET" && TRACE_LIST_RE.test(req.url)) {
        return ok(listPayload)
      }
      return err(404, { detail: "unhandled test route" })
    })
  }

  it("shows a loading state while traces are in flight", () => {
    const gate = deferred<Response>()
    installFetchStub((req) => {
      if (req.method === "GET" && TRACE_LIST_RE.test(req.url)) {
        return gate.promise
      }
      return err(404, { detail: "unhandled test route" })
    })
    renderActivityPage()

    expect(screen.getByRole("status")).toHaveTextContent(/loading activity/i)
    gate.resolve(ok(traceListFixture()))
  })

  it("shows an error state with retry when the list fails", async () => {
    installFetchStub((req) => {
      if (req.method === "GET" && TRACE_LIST_RE.test(req.url)) {
        return err(503, { detail: "traces unavailable" })
      }
      return err(404, { detail: "unhandled test route" })
    })
    renderActivityPage()

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(/traces unavailable/i)
    })
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument()
  })

  it("shows an empty state when no traces were recorded", async () => {
    stubActivity({ items: [], generated_at: "2026-09-29T09:25:00.000000Z" })
    renderActivityPage()

    await waitFor(() => {
      expect(screen.getByText(/no traces recorded yet/i)).toBeInTheDocument()
    })
    expect(screen.queryByRole("table")).not.toBeInTheDocument()
  })

  it("filters the list through the Search/Fetch segmented control", async () => {
    const stub = stubActivity()
    const user = userEvent.setup()
    renderActivityPage()

    await waitFor(() => {
      expect(screen.getAllByText("Keenable").length).toBeGreaterThan(0)
    })
    const group = screen.getByRole("group", { name: "Operation" })
    expect(
      within(group).getByRole("button", { name: "All" }).getAttribute("aria-pressed")
    ).toBe("true")

    await user.click(within(group).getByRole("button", { name: "Fetch" }))
    await waitFor(() => {
      expect(
        stub.requestsTo(`${TRACES}?limit=50&operation=fetch`)
      ).toHaveLength(1)
    })

    await user.click(within(group).getByRole("button", { name: "Search" }))
    await waitFor(() => {
      expect(
        stub.requestsTo(`${TRACES}?limit=50&operation=search`)
      ).toHaveLength(1)
    })
  })

  it("keeps the success trace selectable after the fixture grew to three rows", async () => {
    stubActivity()
    const user = userEvent.setup()
    renderActivityPage()

    await waitFor(() => {
      expect(screen.getAllByRole("button", { name: "View details" })).toHaveLength(3)
    })
    await user.click(screen.getAllByRole("button", { name: "View details" })[1]!)
    await waitFor(() => {
      expect(screen.getByRole("dialog")).toBeInTheDocument()
    })
    expect(screen.getByText("distributed consensus algorithms")).toBeInTheDocument()
    expect(SUCCESS_TRACE_ID).toContain("e1c2")
  })

  it("holds Operation and Outcome in the URL query and reloads page one", async () => {
    const stub = stubActivity()
    const user = userEvent.setup()
    renderActivityPage("?operation=fetch")

    await waitFor(() => {
      expect(stub.requestsTo(`${TRACES}?limit=50&operation=fetch`)).toHaveLength(1)
    })
    const outcome = screen.getByRole("group", { name: "Outcome" })
    expect(
      within(outcome)
        .getAllByRole("button")
        .map((button) => button.textContent)
    ).toEqual(["All", "Success", "Partial", "Error"])

    await user.click(within(outcome).getByRole("button", { name: "Error" }))
    await waitFor(() => {
      expect(stub.requestsTo(`${TRACES}?limit=50&operation=fetch&outcome=error`)).toHaveLength(1)
    })
    expect(screen.getByTestId("location-probe")).toHaveTextContent(
      `/p/${PROJECT_ALPHA_ID}/activity?operation=fetch&outcome=error`
    )

    await user.click(screen.getByRole("combobox", { name: "Provider" }))
    await user.click(screen.getByRole("option", { name: "Firecrawl" }))
    await waitFor(() => {
      expect(
        stub.requestsTo(`${TRACES}?limit=50&operation=fetch&outcome=error&provider=firecrawl`)
      ).toHaveLength(1)
    })
    expect(screen.getByTestId("location-probe")).toHaveTextContent(
      `/p/${PROJECT_ALPHA_ID}/activity?operation=fetch&outcome=error&provider=firecrawl`
    )
  })

  it("appends the next page with Load more and keeps the rows after the detail closes", async () => {
    const stub = installFetchStub((req) => {
      if (req.method === "GET" && TRACE_DETAIL_RE.test(req.url)) return ok(traceDetailFixture())
      if (req.method === "GET" && TRACE_LIST_RE.test(req.url)) {
        if (!req.url.includes("cursor=")) return ok(traceListFixture({ next_cursor: "page-2" }))
        return ok({
          items: [{ ...traceSummaryFixture(), trace_id: "f".repeat(32) }],
          generated_at: "2026-09-29T09:25:00.000000Z",
          next_cursor: null,
        })
      }
      return err(404, { detail: "unhandled test route" })
    })
    const user = userEvent.setup()
    renderActivityPage()

    await user.click(await screen.findByRole("button", { name: "Load more" }))
    await waitFor(() => {
      expect(screen.getAllByRole("button", { name: "View details" })).toHaveLength(4)
    })
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument()
    // The footer states how many traces are loaded, with no "more" once the cursor ends.
    expect(screen.getByText("Showing 4 requests")).toBeInTheDocument()
    expect(stub.requestsTo(`${TRACES}?limit=50&cursor=page-2`)).toHaveLength(1)

    await user.click(screen.getAllByRole("button", { name: "View details" })[1]!)
    await screen.findByRole("dialog")
    await user.keyboard("{Escape}")
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument()
    })
    expect(screen.getAllByRole("button", { name: "View details" })).toHaveLength(4)
  })
})

/**
 * Seven deterministic provider attempts resolve from the direct
 * `span.provider` field, including the failed `parallel` attempt
 * and the empty `exa`/`youcom` responses.
 */
describe("ActivityList seven-provider direct identity", () => {
  function expandedSeven() {
    const detail = mapTraceDetail(aggregatedTraceDetailFixture())
    return render(
      <ActivityList
        {...listProps({
          expandedTraceId: AGGREGATED_TRACE_ID,
          detailsById: {
            [AGGREGATED_TRACE_ID]: { status: "ready", detail, error: null },
          },
        })}
      />
    )
  }

  it("renders seven named provider rows from the direct span fields", () => {
    expandedSeven()

    expect(screen.getAllByRole("button", { name: "View details" })).toHaveLength(10)
    // Scope each name by its attempt latency: the parent list has other
    // provider rows (e.g. the single-provider Keenable trace).
    const expected: Array<[string, number]> = [
      ["Brave Search", 1450],
      ["Keenable", 2025],
      ["Tavily", 3223],
      ["Exa", 1780],
      ["Firecrawl", 2050],
      ["You.com", 2310],
      ["Parallel", 830],
    ]
    for (const [name, latency] of expected) {
      const row = screen.getByText(ms(latency)).closest("tr")!
      expect(within(row).getByText(name)).toBeInTheDocument()
    }
    expect(screen.queryByText(/Provider attempt/)).not.toBeInTheDocument()
    expect(screen.queryByText("Name not recorded")).not.toBeInTheDocument()
  })

  it("names the failed parallel attempt instead of leaving it unnamed", () => {
    expandedSeven()

    const parallelRow = screen.getByText(ms(830)).closest("tr")!
    expect(within(parallelRow).getByText("Parallel")).toBeInTheDocument()
    expect(within(parallelRow).getByText("Error")).toBeInTheDocument()
  })

  it("names the empty exa/youcom responses that still carry provider", () => {
    expandedSeven()

    const exaRow = screen.getByText(ms(1780)).closest("tr")!
    expect(within(exaRow).getByText("Exa")).toBeInTheDocument()
    const youcomRow = screen.getByText(ms(2310)).closest("tr")!
    expect(within(youcomRow).getByText("You.com")).toBeInTheDocument()
  })

  it("shows a logo followed by the catalog name in every provider row", () => {
    expandedSeven()

    const braveRow = screen.getByText(ms(1450)).closest("tr")!
    expect(within(braveRow).getByText("Brave Search")).toBeInTheDocument()
    expect(within(braveRow).getByTestId("provider-logo-brave")).toBeInTheDocument()
    const youcomRow = screen.getByText(ms(2310)).closest("tr")!
    expect(within(youcomRow).getByText("You.com")).toBeInTheDocument()
    expect(within(youcomRow).getByTestId("provider-logo-youcom")).toBeInTheDocument()
  })

  it("labels parent and provider actions with one View details text", () => {
    expandedSeven()

    expect(screen.getAllByRole("button", { name: "View details" })).toHaveLength(10)
    expect(screen.queryByRole("button", { name: "Inspect" })).not.toBeInTheDocument()
  })

  it("shows inline seafoam provenance on cache hits, keeps live rows clean, and logs no console errors", () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {})
    try {
      const items = mapTraceList({
        items: [
          traceSummaryFixture({ trace_id: "a".repeat(32), provider: "brave", duration_ms: 4, cache_hit_tier: "exact", cache_age_seconds: 120, cache_savings_usd: "0.0050" }),
          traceSummaryFixture({ trace_id: "b".repeat(32), provider: "keenable", duration_ms: 248, cache_hit_tier: "miss" }),
          traceSummaryFixture({ trace_id: "c".repeat(32), provider: "exa", duration_ms: 310, cache_hit_tier: "bypass", cache_bypass_reason: "pii:email" }),
          traceSummaryFixture({ trace_id: "d".repeat(32), provider: "brave", duration_ms: 54, cache_hit_tier: "bypass", cache_bypass_reason: "cache_mode_live", cache_mode: "live" }),
          traceSummaryFixture({ trace_id: "e".repeat(32), provider: null, outcome: "error", result_count: null, duration_ms: 10, error: { type: "cache_only_miss", message: "cache_only_miss" }, cache_hit_tier: "miss", cache_mode: "cached", cache_bypass_reason: "cache_miss" }),
          traceSummaryFixture({ trace_id: "f".repeat(32), provider: null, outcome: "error", result_count: null, duration_ms: 8, error: { type: "cache_only_miss", message: "cache_only_miss" }, cache_hit_tier: "bypass", cache_mode: "cached" }),
        ],
        generated_at: "2026-09-29T09:25:00.000000Z",
      })
      const { container } = render(<ActivityList {...listProps({ summaries: items })} />)
      expect(container.firstElementChild).toHaveClass("overflow-x-auto")

      const rows = screen.getAllByRole("row").slice(1)
      const hitBadge = within(rows[0]!).getByText("Exact match")
      expect(hitBadge.tagName).toBe("SPAN")
      expect(hitBadge).toHaveClass("text-[var(--accent-seafoam)]")
      expect(hitBadge.className).not.toContain("border")
      expect(hitBadge.parentElement).toHaveClass("flex-nowrap")
      expect(hitBadge.closest("td")).toHaveClass("whitespace-nowrap")
      const hitLatency = within(rows[0]!).getByText("4 ms")
      expect(hitLatency).toHaveClass("text-[var(--accent-seafoam)]")
      expect(hitLatency).toHaveAttribute("title", "Est. avoided $0.0050 (not invoice reduction)")

      expect(within(rows[1]!).queryByText("Live")).not.toBeInTheDocument()
      expect(within(rows[1]!).getByText("248 ms")).not.toHaveClass("text-[var(--accent-seafoam)]")

      const bypassBadge = within(rows[2]!).getByText("Bypass")
      expect(bypassBadge).toHaveAttribute("title", "Personal data detected")
      expect(within(rows[3]!).queryByText("Bypass")).not.toBeInTheDocument()
      expect(within(rows[4]!).getByText("Not in cache")).toBeInTheDocument()
      expect(within(rows[4]!).queryByText("Live")).not.toBeInTheDocument()
      expect(within(rows[5]!).getByText("Bypass")).toBeInTheDocument()
      expect(within(rows[5]!).queryByText("Not in cache")).not.toBeInTheDocument()
      expect(container.textContent).not.toMatch(/pii:email|cache_mode_live|cache_only_miss/)
      expect(errorSpy).not.toHaveBeenCalled()
    } finally {
      errorSpy.mockRestore()
    }
  })
})
