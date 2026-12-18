import { describe, expect, it } from "vitest"
import { PRESETS_FIXTURE, bindingFixture } from "@/test/modelsFixtures"
import { applyPreset, draftFromBinding, endpointProtocols, presetBaseUrl, storedKeyWillDrop } from "./bindingDraft"
import type { ModelProviderPreset } from "./modelsTypes"

const preset = (id: string): ModelProviderPreset => {
  const found = PRESETS_FIXTURE.find((p) => p.id === id)
  if (!found) throw new Error(`missing preset ${id}`)
  return found
}

describe("endpointProtocols", () => {
  it("offers only the HTTP protocols each slot accepts", () => {
    expect(endpointProtocols("embedding")).toEqual(["openai_compat", "tei"])
    expect(endpointProtocols("rerank")).toEqual(["tei", "cohere_v2", "openai_compat"])
    expect(endpointProtocols("decisions")).toEqual(["systemone_http"])
  })
})

describe("presetBaseUrl", () => {
  it("prefers the per-capability endpoint, then the default, and has none without a preset", () => {
    expect(presetBaseUrl(preset("cohere"), "embedding")).toBe("https://api.cohere.com/compatibility/v1")
    expect(presetBaseUrl(preset("cohere"), "rerank")).toBe("https://api.cohere.com")
    expect(presetBaseUrl(preset("custom"), "rerank")).toBeNull()
    expect(presetBaseUrl(null, "rerank")).toBeNull()
    expect(applyPreset(draftFromBinding(bindingFixture()), preset("cohere"), "embedding").base_url).toBe("https://api.cohere.com/compatibility/v1")
  })
})

describe("applyPreset", () => {
  it("drops a typed draft key and model when switching provider, so a key never follows a new origin", () => {
    const typed = { ...draftFromBinding(bindingFixture()), api_key: "sk-openrouter-draft-only", model: "baai/bge-m3" }
    const switched = applyPreset(typed, preset("tei"), "rerank")
    expect(switched).toMatchObject({ provider_preset: "tei", backend: "tei", base_url: "http://localhost:8080", api_key: "", model: "" })
    expect(applyPreset(typed, preset("openrouter"), "rerank")).toBe(typed)
  })
})

describe("storedKeyWillDrop", () => {
  const decisions = bindingFixture({
    provider_preset: "openrouter", backend: "systemone_http", base_url: null, api_key_configured: true, vault_origin: "https://openrouter.ai",
  })
  const defaultUrl = presetBaseUrl(preset("openrouter"), "decisions")

  it("resolves an empty endpoint to the provider default, so an untouched slot does not warn", () => {
    expect(storedKeyWillDrop(decisions, draftFromBinding(decisions), defaultUrl)).toBe(false)
    expect(storedKeyWillDrop(decisions, { ...draftFromBinding(decisions), base_url: "https://OpenRouter.ai/api" }, defaultUrl)).toBe(false)
  })

  it("warns for a new origin or an endpoint with no default, unless a new key is typed or the key is cleared", () => {
    const moved = { ...draftFromBinding(decisions), base_url: "https://gateway.example" }
    expect(storedKeyWillDrop(decisions, moved, defaultUrl)).toBe(true)
    expect(storedKeyWillDrop(decisions, draftFromBinding(decisions), null)).toBe(true)
    expect(storedKeyWillDrop(decisions, { ...moved, api_key: "sk-new" }, defaultUrl)).toBe(false)
    expect(storedKeyWillDrop(decisions, { ...moved, clear_api_key: true }, defaultUrl)).toBe(false)
    expect(storedKeyWillDrop({ ...decisions, api_key_configured: false }, moved, defaultUrl)).toBe(false)
    expect(storedKeyWillDrop(null, moved, defaultUrl)).toBe(false)
  })
})
