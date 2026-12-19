import { describe, expect, it } from "vitest"
import { formatTraceBilling } from "./traceRowPresentation"

describe("formatTraceBilling precision (#272 §3.4)", () => {
  it("shows billed request costs with four decimals, like per-call prices", () => {
    expect(formatTraceBilling(true, "0.007", "success").primary).toBe("$0.0070")
    expect(formatTraceBilling(true, "0.0076", "success").primary).toBe("$0.0076")
    expect(formatTraceBilling(true, "0.00005", "success").primary).toBe("$0.00005")
    expect(formatTraceBilling(true, "1.25", "success").detailText).toBe("$1.2500 Billed")
  })
})
