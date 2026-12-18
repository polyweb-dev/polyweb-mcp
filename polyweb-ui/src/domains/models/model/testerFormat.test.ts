import { describe, expect, it } from "vitest"
import type { ModelConnectionTestResponse } from "./modelsTypes"
import { decisionRows, dimensionText, sampleLines, scrubTestResult } from "./testerFormat"

const BASE_RESULT: ModelConnectionTestResponse = {
  ok: true, capability: "decisions", latency_ms: 42, dimensions: null, configured_dimensions: null,
  dimension_mismatch: false, score: 0.92, decision: null, details: null, error: null, tested_at: "2026-01-01T00:00:00Z",
}

describe("testerFormat", () => {
  it("extracts nested custom Decisions choices, preserves model underscores, and formats volatility labels", () => {
    expect(decisionRows({
      selection: { choice: "realtime", confidence: 0.92 },
      score: { noul: 0.85 },
      model: "org/model_v1",
      category: "semi_static",
    })).toEqual([
      ["Choice", "Real-time"],
      ["Confidence", "0.920"],
      ["Score noul", "0.850"],
      ["Model", "org/model_v1"],
      ["Category", "Semi-static"],
    ])
    expect(decisionRows(null)).toEqual([])
  })

  it("recursively scrubs secrets from error, details, and decision payloads", () => {
    const key = "sk-live-secret-999999"
    const scrubbed = scrubTestResult({
      ...BASE_RESULT,
      error: `rejected ${key}`,
      details: `echo ${encodeURIComponent(key)}`,
      decision: { selection: { choice: `picked ${key}` }, [key]: "val" },
    }, [key])
    expect(scrubbed.error).not.toContain(key)
    expect(scrubbed.details).not.toContain(encodeURIComponent(key))
    expect(JSON.stringify(scrubbed.decision)).not.toContain(key)
  })

  it("formats embedding dimensions and parses non-blank sample lines", () => {
    expect(dimensionText({ ...BASE_RESULT, dimensions: 1024 })).toBe("1024-dimensional vectors")
    expect(dimensionText({ ...BASE_RESULT, dimensions: 768, configured_dimensions: 512, dimension_mismatch: true }))
      .toBe("Detected 768d, configured 512d")
    expect(dimensionText(BASE_RESULT)).toBeNull()
    expect(sampleLines("  first \n\n second  \n")).toEqual(["first", "second"])
  })
})
