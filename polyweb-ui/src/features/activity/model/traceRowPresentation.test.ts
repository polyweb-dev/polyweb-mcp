import { describe, expect, it } from "vitest"
import { formatTraceBilling } from "./traceRowPresentation"

describe("formatTraceBilling precision (#272 §3.4)", () => {
  it("shows billed request costs with four decimals, like per-call prices", () => {
    expect(formatTraceBilling(true, "0.007", "success").primary).toBe("$0.0070")
    expect(formatTraceBilling(true, "0.0076", "success").primary).toBe("$0.0076")
    expect(formatTraceBilling(true, "0.00005", "success").primary).toBe("$0.00005")
    expect(formatTraceBilling(true, "1.25", "success").detailText).toBe("$1.2500 Billed")
  })

  it("distinguishes 0 credits, estimated multi-credits, and pending metering", () => {
    const zero = formatTraceBilling(false, "0", "success", { nativeUnits: 0, unitKind: "CREDIT" })
    expect(zero.primary).toBe("$0.00")
    expect(zero.secondary).toBe("0 cr")
    expect(zero.detailText).toBe("$0.00 · 0 credits")

    const est = formatTraceBilling(true, "0.0282", "success", {
      nativeUnits: 15, unitKind: "CREDIT", costEstimated: true,
    })
    expect(est.primary).toBe("~$0.0282")
    expect(est.secondary).toBe("15 cr")
    expect(est.detailText).toBe("~$0.0282 · 15 credits")

    const pending = formatTraceBilling(null, null, "success", { pendingMetering: true })
    expect(pending.primary).toBe("Pending")
    expect(pending.detailText).toBe("Pending metering")
  })
})
