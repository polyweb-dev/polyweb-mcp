import { describe, expect, it } from "vitest"
import type { TraceStage } from "@/domains/activity"
import { traceEventLabel, traceEventOffsetText, traceSpanPurpose } from "./traceSpanPresentation"

describe("traceEventLabel", () => {
  it("names the recorded provider and request events in plain words", () => {
    expect(traceEventLabel("polyweb.provider.request")).toBe("Provider request")
    expect(traceEventLabel("polyweb.provider.response")).toBe("Provider response")
    expect(traceEventLabel("polyweb.response")).toBe("Response")
  })

  it("reads an unknown event as its last two segments", () => {
    expect(traceEventLabel("polyweb.cache.hit_miss")).toBe("Cache hit miss")
    expect(traceEventLabel("")).toBe("Event")
  })
})

describe("traceEventOffsetText", () => {
  it("states when the event happened relative to the trace start", () => {
    expect(traceEventOffsetText("2026-11-07T12:24:32.139Z", "2026-11-07T12:24:31.935Z")).toBe("+204 ms")
    expect(traceEventOffsetText("2026-11-07T12:24:33.435Z", "2026-11-07T12:24:31.935Z")).toBe(
      "+1,500 ms"
    )
  })

  it("keeps the raw timestamp when either time cannot be read", () => {
    expect(traceEventOffsetText("not-a-time", "2026-11-07T12:24:31.935Z")).toBe("not-a-time")
  })
})

describe("traceSpanPurpose", () => {
  it("explains cache lookup spans when no span events were recorded", () => {
    const stage: TraceStage = { spanId: "1", parentSpanId: null, name: "polyweb.cache.lookup", label: "Cache lookup", providerId: null, kind: "internal", startedAt: "2026-11-07T12:24:31.935Z", durationMs: 1, offsetMs: 0, outcome: "success", error: null, events: [] }
    expect(traceSpanPurpose(stage)).toBe("Checked the cache before calling upstream providers")
    expect(traceSpanPurpose({ ...stage, name: "polyweb.route" })).toMatch(/No events were recorded/)
    expect(traceSpanPurpose({ ...stage, events: [{ name: "e", timestamp: stage.startedAt, attributes: {} }] })).toBeNull()
  })
})
