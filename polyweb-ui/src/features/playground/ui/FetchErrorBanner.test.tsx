import React from "react"
import { describe, it, expect } from "vitest"
import { render, screen } from "@testing-library/react"
import { FetchErrorBanner } from "./FetchErrorBanner"

describe("FetchErrorBanner", () => {
  it("renders bot blocked error state", () => {
    render(<FetchErrorBanner error="tinyfish: bot_blocked: target site blocked automated bot access" />)

    expect(screen.getByRole("alert")).toBeInTheDocument()
    expect(screen.getByText("Target Site Access Blocked")).toBeInTheDocument()
    expect(
      screen.getByText(/target site \(e\.g\., LinkedIn\) restricts automated bots/i)
    ).toBeInTheDocument()
    expect(
      screen.getByText("tinyfish: bot_blocked: target site blocked automated bot access")
    ).toBeInTheDocument()
  })

  it("renders 403 access denied as bot blocked", () => {
    render(<FetchErrorBanner error="firecrawl: http_error: HTTP 403 access denied" />)

    expect(screen.getByText("Target Site Access Blocked")).toBeInTheDocument()
  })

  it("renders timeout error state", () => {
    render(<FetchErrorBanner error="Request timed out; please try again" />)

    expect(screen.getByText("Fetch Request Timed Out")).toBeInTheDocument()
    expect(
      screen.getByText(/did not respond within the timeout window/i)
    ).toBeInTheDocument()
  })

  it("renders project policy denial without mislabeling as bot-blocked", () => {
    render(
      <FetchErrorBanner error="ScrapeCreators multi-credit operations are disabled for this project. Enable them in Project Settings → ScrapeCreators." />
    )

    expect(screen.getByText("Blocked by Project Policy")).toBeInTheDocument()
    expect(screen.queryByText("Target Site Access Blocked")).not.toBeInTheDocument()
  })

  it("renders quota exhausted error state", () => {
    render(<FetchErrorBanner error="tavily: quota_exhausted: out of credits" />)

    expect(screen.getByText("Provider Quota Exhausted")).toBeInTheDocument()
    expect(
      screen.getByText(/no remaining credits/i)
    ).toBeInTheDocument()
  })

  it("renders general failure fallback state", () => {
    render(<FetchErrorBanner error="provider: fetch_failed: unknown error" />)

    expect(screen.getByText("Document Fetch Failed")).toBeInTheDocument()
    expect(
      screen.getByText(/unable to extract readable content/i)
    ).toBeInTheDocument()
    expect(screen.getByText("provider: fetch_failed: unknown error")).toBeInTheDocument()
  })

  it("renders a clear non-destructive Not in cache / Cache bypassed banner for 504 cache_only_miss", () => {
    const { rerender } = render(<FetchErrorBanner error="Not in cache. Switch cache mode to Auto or Live to fetch upstream" />)
    const status = screen.getByRole("status")
    expect(status).toHaveClass("border-[var(--status-warning)]/35")
    expect(screen.getByText("Not in cache")).toBeInTheDocument()
    expect(screen.getByText("Switch cache mode to Auto or Live to fetch upstream")).toBeInTheDocument()

    rerender(<FetchErrorBanner error="Cache bypassed. Zero data retention. Switch cache mode to Live to fetch upstream" />)
    expect(screen.getByRole("status")).toHaveClass("border-[var(--status-warning)]/35")
    expect(screen.getByText("Cache bypassed")).toBeInTheDocument()
    expect(screen.getByText("Zero data retention. Switch cache mode to Live to fetch upstream")).toBeInTheDocument()
  })
})
