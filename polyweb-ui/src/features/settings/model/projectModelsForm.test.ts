import { describe, expect, it } from "vitest"
import { PROJECT_ALPHA_ID } from "@/test/accessFixtures"
import { PRESETS_FIXTURE, bindingFixture, projectModelsFixture } from "@/test/modelsFixtures"
import { buildProjectModelsUpdate, currentOverride, overrideChanges, switchMode } from "./projectModelsForm"

const CLEAN_OFF = {
  enabled: false, deployment_mode: "custom", provider_preset: "custom", backend: "none", base_url: null, model: null, dimensions: null, timeout_ms: 5000,
}

describe("switchMode", () => {
  it("writes a clean disabled binding when going straight from Inherit to Off, never a seeded provider or URL", () => {
    const base = projectModelsFixture(PROJECT_ALPHA_ID)
    const systemDecisions = bindingFixture({ deployment_mode: "self_hosted", provider_preset: "local_systemone", backend: "systemone_http", base_url: "http://localhost:8080" })
    const loaded = { ...base, system_defaults: base.system_defaults && { ...base.system_defaults, decisions: systemDecisions } }
    const off = switchMode({ current: currentOverride(loaded, {}, "decisions"), mode: "off", loaded, cap: "decisions", presets: PRESETS_FIXTURE })
    expect(off).toEqual({ mode: "off", binding: null })
    expect(buildProjectModelsUpdate(loaded, { rerank: currentOverride(loaded, {}, "rerank"), decisions: off })).toEqual({ expected_revision: 4, decisions: CLEAN_OFF })
  })

  it("seeds Custom from the system binding, and keeps that draft (disabled) when switching on to Off", () => {
    const loaded = projectModelsFixture(PROJECT_ALPHA_ID)
    const custom = switchMode({ current: currentOverride(loaded, {}, "rerank"), mode: "custom", loaded, cap: "rerank", presets: PRESETS_FIXTURE })
    expect(custom.binding).toMatchObject({ enabled: true, deployment_mode: "custom", provider_preset: "custom", backend: "openai_compat" })
    const off = switchMode({ current: custom, mode: "off", loaded, cap: "rerank", presets: PRESETS_FIXTURE })
    expect(off.binding).toMatchObject({ enabled: false, provider_preset: "custom" })
  })

  it("leaves no pending change when a typed override is reverted to Inherit", () => {
    const loaded = projectModelsFixture(PROJECT_ALPHA_ID)
    const custom = switchMode({ current: currentOverride(loaded, {}, "rerank"), mode: "custom", loaded, cap: "rerank", presets: PRESETS_FIXTURE })
    const typed = { ...custom, binding: custom.binding && { ...custom.binding, api_key: "sk-tei-draft" } }
    expect(overrideChanges(loaded, typed, "rerank")).toBe(1)
    expect(overrideChanges(loaded, switchMode({ current: typed, mode: "inherit", loaded, cap: "rerank", presets: PRESETS_FIXTURE }), "rerank")).toBe(0)
  })
})
