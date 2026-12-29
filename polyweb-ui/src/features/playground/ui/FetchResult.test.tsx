import { describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import type { FetchResponse } from "@/domains/execution"
import { FetchResult } from "./FetchResult"

function fetchResponse(overrides: Partial<FetchResponse> = {}): FetchResponse {
  return {
    document: {
      url: "https://example.com/parity-doc",
      title: "Parity document",
      content: "# Parity\n\nBody.",
      markdown: "# Parity\n\nBody.",
      providerId: "keenable",
      // Raw wire value on purpose: the badge must resolve the catalog name.
      providerName: "keenable",
      statusCode: null,
      contentLength: 16,
      executionTimeMs: 120,
    },
    providerId: "keenable",
    fallbackChain: ["keenable"],
    costEstimateCredits: 1,
    executionTimeMs: 120,
    timestamp: "2026-09-29T00:00:00.000Z",
    ...overrides,
  }
}

/**
 * FetchResult (Item 1): the provider badge resolves the raw wire value
 * through providerIdentity, so `keenable` shows Keenable and `you` shows
 * You.com with the catalog logo. Copy keeps its markdown feedback.
 */
describe("FetchResult", () => {
  it("shows the Keenable catalog name with its logo for the raw wire value", () => {
    render(<FetchResult result={fetchResponse()} copied={false} onCopy={() => {}} />)

    expect(screen.getByText("Keenable")).toBeInTheDocument()
    expect(screen.queryByText("keenable")).not.toBeInTheDocument()
    expect(screen.getByTestId("provider-logo-keenable")).toBeInTheDocument()
  })

  it("shows the You.com catalog name with its logo for the raw you value", () => {
    render(
      <FetchResult
        result={fetchResponse({
          document: {
            url: "https://example.com/parity-doc",
            title: "Parity document",
            content: "# Parity\n\nBody.",
            markdown: "# Parity\n\nBody.",
            providerId: "youcom",
            providerName: "you",
            statusCode: null,
            contentLength: 16,
            executionTimeMs: 120,
          },
          providerId: "youcom",
          fallbackChain: ["youcom"],
        })}
        copied={false}
        onCopy={() => {}}
      />
    )

    expect(screen.getByText("You.com")).toBeInTheDocument()
    expect(screen.queryByText("you", { exact: true })).not.toBeInTheDocument()
    expect(screen.getByTestId("provider-logo-youcom")).toBeInTheDocument()
  })

  it("shows document metadata with byte length and execution time", () => {
    render(<FetchResult result={fetchResponse()} copied={false} onCopy={() => {}} />)

    expect(screen.getByText("Document metadata")).toBeInTheDocument()
    expect(screen.getByText("Parity document")).toBeInTheDocument()
    expect(screen.getByText("https://example.com/parity-doc")).toBeInTheDocument()
    expect(screen.getByText("15 bytes")).toBeInTheDocument()
    // Shared latency format ("120 ms"; the space lands with the shared formatter).
    expect(screen.getByText(/^120 ?ms$/)).toBeInTheDocument()
    expect(screen.getByText("Parsed markdown")).toBeInTheDocument()
    // The read-only source URL is a link, not an input-like box.
    expect(screen.getByRole("link", { name: "https://example.com/parity-doc" })).toHaveAttribute(
      "href",
      "https://example.com/parity-doc"
    )
    // The backend never sends an HTTP status, so no always-empty row is shown.
    expect(screen.queryByText("Status code")).not.toBeInTheDocument()
  })

  it("hands the markdown to onCopy and confirms the copied state", async () => {
    const user = userEvent.setup()
    const onCopy = vi.fn()
    const { rerender } = render(
      <FetchResult result={fetchResponse()} copied={false} onCopy={onCopy} />
    )

    await user.click(screen.getByRole("button", { name: "Copy markdown" }))
    expect(onCopy).toHaveBeenCalledTimes(1)
    expect(onCopy).toHaveBeenCalledWith("# Parity\n\nBody.")

    rerender(<FetchResult result={fetchResponse()} copied onCopy={onCopy} />)
    expect(screen.getByRole("button", { name: "Copied" })).toBeInTheDocument()
    expect(screen.getByText(/# Parity/)).toBeInTheDocument()
  })

  it("wraps long URL titles and shows cache provenance with Originally from and seafoam latency", () => {
    const longUrl = "https://docs.python.org/3/library/asyncio-task.html#very-deep-anchor-segment"
    render(
      <FetchResult
        result={fetchResponse({
          document: { ...fetchResponse().document, title: longUrl, url: longUrl },
          executionTimeMs: 9,
          costUnitKind: "FREE",
          costUsd: 0,
          cache: {
            cached: true, tier: "url", origin: "local", ageSeconds: 240, ttlSeconds: 3600, ttlRemainingSeconds: 3360,
            category: "semi_static", cachedItemCount: 1, liveItemCount: 0, estimatedSavingsUsd: 0.005,
          },
        })}
        copied={false}
        onCopy={() => {}}
      />
    )
    const heading = screen.getByRole("heading", { name: longUrl })
    expect(heading).toHaveClass("[overflow-wrap:anywhere]")
    const sourceValue = screen.getByText("URL")
    expect(sourceValue).toHaveClass("font-medium", "text-[var(--accent-seafoam)]")
    expect(sourceValue).not.toHaveClass("border")
    expect(sourceValue).not.toHaveClass("text-[11px]")
    expect(screen.getByText("Originally from")).toBeInTheDocument()
    expect(screen.queryByText("Provider")).toBeNull()
    expect(screen.getByText("4m")).toBeInTheDocument()
    expect(screen.getByText("56m")).toBeInTheDocument()
    expect(screen.getByText("Semi-static")).toBeInTheDocument()
    expect(screen.queryByText("semi_static")).toBeNull()
    expect(screen.getByText("Est. avoided")).toBeInTheDocument()
    const saved = screen.getByText("$0.0050")
    expect(saved).toBeInTheDocument()
    expect(saved.parentElement).toHaveAttribute("title", expect.stringMatching(/not an actual invoice reduction/i))
    expect(screen.queryByText("Charge")).toBeNull()
    expect(screen.getByText("9 ms")).toHaveClass("text-[var(--accent-seafoam)]")

    render(
      <FetchResult
        result={fetchResponse({
          cache: { cached: false, tier: "bypass", bypassReason: "cache_mode_live", category: "semi_static", cachedItemCount: 0, liveItemCount: 1 },
        })}
        copied={false}
        onCopy={() => {}}
      />
    )
    const liveValue = screen.getByText("Live")
    expect(liveValue).toHaveAttribute("title", "Bypassed by Live cache mode")
    expect(liveValue).toHaveClass("text-[var(--text-strong)]")
    expect(liveValue).not.toHaveClass("border")
    expect(liveValue).not.toHaveClass("text-[11px]")
    expect(screen.getAllByText("Semi-static")).toHaveLength(1)
  })

  it("shows ScrapeCreators route, credits/pending charge, continuation, structured metadata, and View details popup", async () => {
    const user = userEvent.setup()
    const onLoadNextPage = vi.fn()
    const renderTraceDetails = vi.fn((req) => (
      <div role="dialog" aria-label="Trace detail">
        <span>trace {req.traceId}</span>
        <button type="button" onClick={req.onClose}>Close</button>
      </div>
    ))
    const traceId = "c".repeat(32)
    render(
      <FetchResult
        result={fetchResponse({
          providerId: "scrapecreators",
          document: {
            ...fetchResponse().document,
            providerId: "scrapecreators",
            providerName: "scrapecreators",
            metadata: { author: "@creator", likes: 420, api_key: "sc_live_hidden_00000000" },
          },
          costEstimateCredits: 0,
          costUnitKind: "CREDIT",
          costUsd: 0,
          costSource: "reported",
          retryCount: 1,
          traceId,
          providerMetadata: { platform: "instagram", resource: "comments", nextCursor: "cur-2", hasMore: true },
          cache: { cached: true, tier: "upstream", origin: "upstream", cachedItemCount: 1, liveItemCount: 0, estimatedSavingsUsd: 0.00188 },
        })}
        copied={false}
        onCopy={() => {}}
        renderTraceDetails={renderTraceDetails}
        onLoadNextPage={onLoadNextPage}
      />
    )
    expect(screen.getByText("Instagram · Comments")).toBeInTheDocument()
    expect(screen.getByText("0 credits ($0.00)")).toBeInTheDocument()
    expect(screen.getByText("Upstream cache")).toBeInTheDocument()
    expect(screen.getByText("Upstream")).toBeInTheDocument()
    expect(screen.getByText("@creator")).toBeInTheDocument()
    expect(screen.queryByText(/sc_live_hidden/)).toBeNull()

    await user.click(screen.getByRole("button", { name: "Load next page" }))
    expect(onLoadNextPage).toHaveBeenCalledWith("cur-2")

    await user.click(screen.getByRole("button", { name: "View details" }))
    expect(screen.getByText(`trace ${traceId}`)).toBeInTheDocument()
  })
})
