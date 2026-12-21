import { describe, expect, it } from "vitest"
import { discoveryErrorText, modelFacts } from "./modelFormat"

describe("discoveryErrorText & modelFacts pricing", () => {
  it("explains auth rejections, missing model lists, custom errors, and empty failures", () => {
    expect(discoveryErrorText("denied", 401)).toBe(
      "Endpoint rejected the request (401). Add an API key or adjust the server's auth settings",
    )
    expect(discoveryErrorText("forbidden", 403)).toBe(
      "Endpoint rejected the request (403). Add an API key or adjust the server's auth settings",
    )
    expect(discoveryErrorText("not found", 404)).toBe(
      "This endpoint does not list models (404). Enter a model ID by hand",
    )
    expect(discoveryErrorText("  upstream timed out... ", 502)).toBe("Upstream timed out")
    expect(discoveryErrorText("   ", null)).toBe("Could not load models from this endpoint")
    expect(discoveryErrorText(null, null)).toBe("Could not load models from this endpoint")
  })

  it("ignores negative and empty pricing values while rendering Free and positive rates", () => {
    const base = {
      id: "m", name: "M", provider: "openrouter", description: null, context_length: null,
      dimensions: null, capabilities: ["embedding" as const], raw_id: "m",
    }
    expect(modelFacts({ ...base, pricing: { prompt: "-1" } })).toEqual([])
    expect(modelFacts({ ...base, pricing: { prompt: "" } })).toEqual([])
    expect(modelFacts({ ...base, pricing: { prompt: "0" } })).toEqual(["Free"])
    expect(modelFacts({ ...base, pricing: { prompt: "0.000001" } })).toEqual(["$1 / 1M prompt"])
  })
})
