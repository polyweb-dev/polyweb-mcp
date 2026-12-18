import { describe, expect, it } from "vitest"
import {
  applyEnabled, countDraftChanges, draftFromBinding, embeddingFingerprintChanges,
  isBindingActive, toBindingUpdate, validateDraft,
} from "./bindingDraft"
import type { CapabilityBinding, ModelProviderPreset } from "./modelsTypes"

const OPENROUTER: ModelProviderPreset = {
  id: "openrouter", label: "OpenRouter", deployment_mode: "cloud", protocol: "openai_compat",
  capability_protocols: { decisions: "systemone_http" }, default_base_url: "https://openrouter.ai/api/v1",
  capability_base_urls: { decisions: "https://openrouter.ai" }, discovery_strategy: "openrouter_models",
  requires_api_key: true, supports_keyless: false, docs_url: null, api_key_url: null,
  supported_capabilities: ["embedding", "rerank", "decisions"],
}

const TEI: ModelProviderPreset = {
  id: "tei", label: "TEI", deployment_mode: "self_hosted", protocol: "tei",
  capability_protocols: {}, default_base_url: "http://localhost:8080", capability_base_urls: {},
  discovery_strategy: "tei_info", requires_api_key: false, supports_keyless: true, docs_url: null,
  api_key_url: null, supported_capabilities: ["embedding", "rerank"],
}

const PRESETS = [OPENROUTER, TEI]

const BINDING: CapabilityBinding = {
  enabled: true, deployment_mode: "cloud", provider_preset: "openrouter", backend: "openai_compat",
  base_url: "https://openrouter.ai/api/v1", model: "baai/bge-m3", dimensions: 1024, timeout_ms: 5000,
  api_key_configured: true, api_key_hint: "****1234", vault_slot: "cache.embedding.r1", vault_origin: "https://openrouter.ai",
}

describe("bindingDraft core helpers", () => {
  it("toggles enabled across active, matching preset, same-mode fallback, and cross-mode fallback", () => {
    const active = draftFromBinding(BINDING)
    expect(isBindingActive(active)).toBe(true)
    expect(applyEnabled(active, false, PRESETS, "embedding").enabled).toBe(false)
    expect(applyEnabled(active, true, PRESETS, "embedding").enabled).toBe(true)

    const matchingOff = { ...active, enabled: false, backend: "none" as const, base_url: "" }
    expect(applyEnabled(matchingOff, true, PRESETS, "decisions")).toMatchObject({
      enabled: true, backend: "systemone_http", base_url: "https://openrouter.ai", clear_api_key: false,
    })

    const unknownSameMode = { ...matchingOff, provider_preset: "unknown" }
    expect(applyEnabled(unknownSameMode, true, PRESETS, "rerank")).toMatchObject({ enabled: true, provider_preset: "openrouter" })

    const fallbackMode = { ...matchingOff, deployment_mode: "local" as const, provider_preset: "unknown" }
    expect(applyEnabled(fallbackMode, true, PRESETS, "rerank")).toMatchObject({ enabled: true, deployment_mode: "cloud", provider_preset: "openrouter" })

    expect(applyEnabled(fallbackMode, true, [], "rerank")).toMatchObject({ enabled: true, deployment_mode: "local" })
  })

  it("validates URLs and dimensions, counts changes, detects fingerprint shifts, and builds updates", () => {
    const draft = draftFromBinding(BINDING)
    expect(validateDraft(draft, "embedding")).toEqual({})
    expect(validateDraft({ ...draft, base_url: "not-a-url", dimensions: "1e3" }, "embedding")).toMatchObject({
      base_url: expect.any(String), dimensions: expect.any(String),
    })
    expect(countDraftChanges(BINDING, draft, "embedding")).toBe(0)
    expect(countDraftChanges(null, draft, "embedding")).toBe(1)
    expect(countDraftChanges({ ...BINDING, backend: "fastembed", base_url: null }, { ...draft, backend: "fastembed", base_url: "", api_key: "sk-ignored" }, "embedding")).toBe(0)
    expect(embeddingFingerprintChanges(BINDING, { ...draft, model: "other" })).toBe(true)
    expect(embeddingFingerprintChanges({ ...BINDING, enabled: false, backend: "none" }, { ...draft, enabled: false, backend: "none" })).toBe(false)
    expect(toBindingUpdate({ ...draft, api_key: "sk-1" }, "embedding")).toMatchObject({ api_key: "sk-1" })
    expect(toBindingUpdate({ ...draft, clear_api_key: true }, "embedding")).toMatchObject({ clear_api_key: true })
  })
})

import { applyPreset, endpointProtocols, presetBaseUrl, storedKeyWillDrop } from "./bindingDraft"

describe("bindingDraft endpoint & key-drop helpers", () => {
  it("lists endpoint protocols, resolves capability base URLs, and switches presets safely", () => {
    expect(endpointProtocols("embedding")).toEqual(["openai_compat", "tei"])
    expect(endpointProtocols("rerank")).toEqual(["tei", "cohere_v2", "openai_compat"])
    expect(endpointProtocols("decisions")).toEqual(["systemone_http"])
    expect(presetBaseUrl(OPENROUTER, "decisions")).toBe("https://openrouter.ai")
    expect(presetBaseUrl(OPENROUTER, "embedding")).toBe("https://openrouter.ai/api/v1")
    expect(presetBaseUrl(null, "rerank")).toBeNull()

    const typed = { ...draftFromBinding(BINDING), api_key: "sk-draft", model: "baai/bge-m3" }
    expect(applyPreset(typed, TEI, "rerank")).toMatchObject({ provider_preset: "tei", api_key: "", model: "" })
    expect(applyPreset(typed, OPENROUTER, "rerank")).toBe(typed)
  })

  it("detects stored vault key drop across default URLs, origin shifts, and malformed URLs", () => {
    const saved = { ...BINDING, base_url: null, vault_origin: "https://openrouter.ai" }
    const draft = draftFromBinding(saved)
    expect(storedKeyWillDrop(null, draft, null)).toBe(false)
    expect(storedKeyWillDrop({ ...saved, api_key_configured: false }, draft, null)).toBe(false)
    expect(storedKeyWillDrop(saved, { ...draft, api_key: "sk-new" }, null)).toBe(false)
    expect(storedKeyWillDrop(saved, { ...draft, clear_api_key: true }, null)).toBe(false)
    expect(storedKeyWillDrop(saved, draft, "https://openrouter.ai")).toBe(false)
    expect(storedKeyWillDrop(saved, { ...draft, base_url: "https://other.example/v1" }, "https://openrouter.ai")).toBe(true)
    expect(storedKeyWillDrop(saved, { ...draft, base_url: "ftp://bad.example" }, null)).toBe(true)
    expect(storedKeyWillDrop(saved, { ...draft, base_url: "not-a-url" }, null)).toBe(true)
    expect(storedKeyWillDrop({ ...saved, vault_origin: null, base_url: "https://openrouter.ai/v1" }, { ...draft, base_url: "https://changed.example/v1" }, null)).toBe(true)
  })
})
