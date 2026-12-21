import { describe, expect, it } from "vitest"
import { formatLatency, formatMs } from "./formatTime"

describe("formatMs", () => {
  it("shows sub-millisecond probes as < 1 ms and everything else like formatLatency", () => {
    expect(formatMs(0.4)).toBe("< 1 ms")
    expect(formatMs(0)).toBe("0 ms")
    expect(formatMs(42.5)).toBe(formatLatency(42.5))
    expect(formatMs(1531)).toBe("1,531 ms")
  })
})
