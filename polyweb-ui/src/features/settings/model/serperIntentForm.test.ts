import { describe, expect, it } from "vitest"
import type { SerperIntentConfig } from "@/domains/settings"
import {
  buildIntentProbe,
  buildIntentUpdate,
  intentKeyStatus,
  matchPresetId,
  originOf,
  storedForm,
  validateIntentForm,
} from "./serperIntentForm"

const CONFIG: SerperIntentConfig = {
  projectId: "p",
  revision: 3,
  systemRevision: 1,
  enabled: true,
  baseUrl: null,
  effectiveBaseUrl: "https://openrouter.ai",
  model: "typesafe/jev-1.14",
  minConfidence: 0.7,
  timeoutMs: 800,
  baseUrlOverride: null,
  systemBaseUrl: null,
  apiKeyConfigured: true,
  systemApiKeyConfigured: true,
}
const OPTIONS = { canManageKey: true, expectedRevision: 3 }

describe("serperIntentForm", () => {
  it("matches presets on the effective endpoint, ignoring a trailing slash and case", () => {
    expect(matchPresetId(storedForm(CONFIG), CONFIG)).toBe("openrouter-jev-1.14")
    expect(matchPresetId({ ...storedForm(CONFIG), baseUrl: "HTTP://localhost:8090/" }, CONFIG)).toBe("local-systemone")
    expect(matchPresetId({ ...storedForm(CONFIG), model: "other" }, CONFIG)).toBe("custom")
  })

  it("sends only changed fields, null for a dropped override, and never a key without the permission", () => {
    expect(buildIntentUpdate(storedForm(CONFIG), CONFIG, OPTIONS)).toBeNull()
    const withOverride = { ...CONFIG, baseUrlOverride: "http://localhost:8090" }
    expect(buildIntentUpdate({ ...storedForm(withOverride), baseUrl: " " }, withOverride, OPTIONS)).toEqual({ expected_revision: 3, base_url: null })
    const edited = { ...storedForm(CONFIG), minConfidence: "0.85", timeoutMs: "1200", apiKey: " k " }
    expect(buildIntentUpdate(edited, CONFIG, OPTIONS)).toEqual({ expected_revision: 3, min_confidence: 0.85, timeout_ms: 1200, api_key: "k" })
    expect(buildIntentUpdate(edited, CONFIG, { ...OPTIONS, canManageKey: false })).not.toHaveProperty("api_key")
  })

  it("validates only a switched-on form", () => {
    const bad = { ...storedForm(CONFIG), baseUrl: "ftp://x", model: " ", minConfidence: "", timeoutMs: "100.5", apiKey: "a b" }
    expect(Object.keys(validateIntentForm(bad)).sort()).toEqual(["apiKey", "baseUrl", "minConfidence", "model", "timeoutMs"])
    expect(validateIntentForm({ ...bad, enabled: false })).toEqual({})
  })

  it("probes the effective endpoint and drops an invalid number or a key marked for clearing", () => {
    const form = { ...storedForm(CONFIG), timeoutMs: "x", apiKey: "k", clearKey: true }
    expect(buildIntentProbe(form, CONFIG, true)).toEqual({ base_url: "https://openrouter.ai", model: "typesafe/jev-1.14", min_confidence: 0.7 })
  })

  it("reads the vault status from origins", () => {
    expect(originOf("https://OpenRouter.ai/api")).toBe("https://openrouter.ai:443")
    expect(originOf("nope")).toBeNull()
    expect(intentKeyStatus(storedForm(CONFIG), CONFIG)).toEqual({ label: "Stored in vault", tone: "success" })
    const moved = { ...storedForm(CONFIG), baseUrl: "http://localhost:8090" }
    expect(intentKeyStatus(moved, CONFIG)?.label).toBe("Will clear on save")
    const noProjectKey = { ...CONFIG, apiKeyConfigured: false }
    expect(intentKeyStatus(storedForm(noProjectKey), noProjectKey)?.label).toBe("System key available")
    expect(intentKeyStatus(moved, noProjectKey)).toBeNull()
  })
})
