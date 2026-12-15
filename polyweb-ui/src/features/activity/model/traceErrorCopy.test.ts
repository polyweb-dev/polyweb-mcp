import { describe, expect, it } from "vitest"
import { formatTraceErrorDisplay } from "./traceRowPresentation"

describe("formatTraceErrorDisplay", () => {
  it("maps stable codes to plain words and never echoes the backend message", () => {
    const display = formatTraceErrorDisplay({ type: "budget_exhausted", message: "Exa budget exhausted; vendor call skipped" })
    expect(display.message).toBe("Spending limit reached")
    expect(display.hint).toMatch(/spending limit/)
    expect(display.code).toBe("budget_exhausted")
    expect(formatTraceErrorDisplay({ type: "rate_limited", message: "Exa rate limit reached (HTTP 429)" }).message).toBe("Too many requests")
    expect(formatTraceErrorDisplay({ type: "circuit_open", message: "x" }).message).toBe("Provider paused after repeated failures")
  })

  it("falls back to the recorded message for unknown codes and hides raw exceptions", () => {
    expect(formatTraceErrorDisplay({ type: "brand_new_code", message: "Something specific" }))
      .toEqual({ message: "Something specific", hint: null, code: "brand_new_code" })
    expect(formatTraceErrorDisplay({ type: "RuntimeError", message: "RuntimeError" }))
      .toEqual({ message: "The request failed", hint: null, code: null })
    expect(formatTraceErrorDisplay({ type: "constructor", message: "" }).message).toBe("Constructor")
  })
})
