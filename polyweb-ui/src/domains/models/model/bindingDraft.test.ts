import { describe, expect, it } from "vitest"
import {
  applyEnabled, applyMode, applyPreset, countDraftChanges, draftFromBinding,
  embeddingFingerprintChanges, endpointProtocols, isBindingActive, presetBaseUrl,
  storedKeyWillDrop, toBindingUpdate, toProbeRequest, validateDraft,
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
  api_key_configured: true, api_key_hint: "****1234", vault_slot: "cache.embedding.r1", vault_origin: "https://openrouter.ai:443",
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
    expect(validateDraft({ ...draft, base_url: "" }, "embedding")).toMatchObject({ base_url: expect.any(String) })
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
    expect(toProbeRequest({ ...draft, api_key: "sk-probe" }, "embedding", { query: "hi" })).toMatchObject({
      capability: "embedding", api_key: "sk-probe", query: "hi",
    })
    expect(toProbeRequest({ ...draft, api_key: "sk-probe", clear_api_key: true }, "embedding")).not.toHaveProperty("api_key")
  })
})

describe("bindingDraft endpoint & key-drop helpers", () => {
  it("lists endpoint protocols, resolves capability base URLs, and resets clear_api_key on switch", () => {
    expect(endpointProtocols("embedding")).toEqual(["openai_compat", "tei"])
    expect(endpointProtocols("rerank")).toEqual(["tei", "cohere_v2", "openai_compat"])
    expect(endpointProtocols("decisions")).toEqual(["systemone_http", "gemini"])
    expect(presetBaseUrl(OPENROUTER, "decisions")).toBe("https://openrouter.ai")
    expect(presetBaseUrl(OPENROUTER, "embedding")).toBe("https://openrouter.ai/api/v1")
    expect(presetBaseUrl(null, "rerank")).toBeNull()

    const typed = { ...draftFromBinding(BINDING), api_key: "sk-draft", clear_api_key: true, model: "baai/bge-m3" }
    expect(applyPreset(typed, TEI, "rerank")).toMatchObject({ provider_preset: "tei", api_key: "", clear_api_key: false, model: "" })
    expect(applyMode(typed, "self_hosted", PRESETS, "rerank")).toMatchObject({ provider_preset: "tei", clear_api_key: false })
    expect(applyPreset(typed, OPENROUTER, "rerank")).toBe(typed)
  })

  it("normalizes backend :443/:80 vault_origin and detects cleared embedding URL key drops", () => {
    const embDraft = draftFromBinding(BINDING)
    // Backend returns explicit :443 port — untouched binding must NOT false-positive.
    expect(storedKeyWillDrop(BINDING, embDraft, "embedding")).toBe(false)
    // Clearing Endpoint URL on embedding tombstones stored key server-side, so warning MUST trigger.
    expect(storedKeyWillDrop(BINDING, { ...embDraft, base_url: "" }, "embedding")).toBe(true)
    expect(storedKeyWillDrop(BINDING, { ...embDraft, base_url: "https://other.example/v1" }, "embedding")).toBe(true)
    expect(storedKeyWillDrop(BINDING, { ...embDraft, api_key: "sk-new", base_url: "https://other.example/v1" }, "embedding")).toBe(false)
    expect(storedKeyWillDrop(BINDING, { ...embDraft, clear_api_key: true, base_url: "https://other.example/v1" }, "embedding")).toBe(false)

    // HTTP :80 vault_origin matches http://localhost without explicit port.
    const httpSaved: CapabilityBinding = { ...BINDING, base_url: "http://localhost/v1", vault_origin: "http://localhost:80" }
    expect(storedKeyWillDrop(httpSaved, draftFromBinding(httpSaved), "embedding")).toBe(false)

    // Decisions systemone_http and gemini default blank base_url server-side.
    const decSaved: CapabilityBinding = {
      ...BINDING, backend: "systemone_http", base_url: null, vault_origin: "https://openrouter.ai:443",
    }
    expect(storedKeyWillDrop(decSaved, draftFromBinding(decSaved), "decisions")).toBe(false)
    const gemSaved: CapabilityBinding = {
      ...BINDING, provider_preset: "google_gemini", backend: "gemini", base_url: null, vault_origin: "https://generativelanguage.googleapis.com:443",
    }
    expect(storedKeyWillDrop(gemSaved, draftFromBinding(gemSaved), "decisions")).toBe(false)
    expect(validateDraft(draftFromBinding(gemSaved), "decisions")).toEqual({})
    expect(storedKeyWillDrop(null, embDraft, "embedding")).toBe(false)
    expect(storedKeyWillDrop({ ...BINDING, api_key_configured: false }, { ...embDraft, base_url: "https://other.example/v1" }, "embedding")).toBe(false)
  })
})
