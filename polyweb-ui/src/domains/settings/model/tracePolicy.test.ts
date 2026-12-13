import { describe, expect, it } from "vitest"
import type { SettingsField } from "./settings"
import {
  METADATA_ONLY_REASON,
  disabledOptionReason,
  numericMax,
} from "./tracePolicy"

function field(id: string, overrides: Partial<SettingsField> = {}): SettingsField {
  return {
    id,
    section: "trace",
    attribute: id.split(".")[1] ?? id,
    effectiveValue: null,
    provenance: "system_default",
    systemDefault: null,
    projectOverride: null,
    overrideAllowed: true,
    systemLimit: null,
    constraintApplied: false,
    ...overrides,
  }
}

describe("disabledOptionReason", () => {
  it("disables full payloads when the system allows metadata only", () => {
    const detail = field("trace.detail", { systemDefault: "metadata", systemLimit: "metadata" })
    expect(disabledOptionReason(detail, "full")).toBe(METADATA_ONLY_REASON)
    expect(disabledOptionReason(detail, "metadata")).toBeNull()
    expect(disabledOptionReason({ ...detail, systemLimit: "full", systemDefault: "full" }, "full")).toBeNull()
  })

  it("leaves unrelated settings unconstrained", () => {
    expect(disabledOptionReason(field("execution.cache_enabled"), "full")).toBeNull()
  })

  it("enforces system ceiling on execution.cache_scope with human labels", () => {
    const projectOnly = field("execution.cache_scope", { systemLimit: "project" })
    expect(disabledOptionReason(projectOnly, "project")).toBeNull()
    expect(disabledOptionReason(projectOnly, "project_private_write")).toBe("System limit is project only")
    expect(disabledOptionReason(projectOnly, "account")).toBe("System limit is project only")

    const privateWrite = field("execution.cache_scope", { systemLimit: "project_private_write" })
    expect(disabledOptionReason(privateWrite, "project")).toBeNull()
    expect(disabledOptionReason(privateWrite, "project_private_write")).toBeNull()
    expect(disabledOptionReason(privateWrite, "account")).toBe("System limit is shared read, private write")
  })
})

describe("numericMax", () => {
  it("caps a numeric field at the system limit", () => {
    expect(numericMax(field("trace.retention_days", { systemLimit: 90 }), 365)).toBe(90)
    expect(numericMax(field("trace.retention_days"), 365)).toBe(365)
  })
})
