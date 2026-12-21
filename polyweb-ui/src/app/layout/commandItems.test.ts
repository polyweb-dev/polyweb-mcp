import { describe, expect, it } from "vitest"
import {
  PROJECT_ALPHA_ID,
  PROJECT_BETA_ID,
  projectAccessFixture,
  projectFixture,
  systemAccessFixture,
} from "@/test/accessFixtures"
import { buildCommandItems, filterCommands } from "./commandItems"

const ALPHA = projectFixture({ id: PROJECT_ALPHA_ID, name: "Alpha", slug: "alpha" })
const BETA = projectFixture({ id: PROJECT_BETA_ID, name: "Beta", slug: "beta" })

function labels(items: { label: string }[]): string[] {
  return items.map((item) => item.label)
}

describe("buildCommandItems", () => {
  it("offers actions, the open project's sections, projects and settings in group order", () => {
    const items = buildCommandItems({
      projects: [BETA, ALPHA],
      project: { id: PROJECT_ALPHA_ID, name: "Alpha", access: projectAccessFixture() },
      systemAccess: systemAccessFixture(["project.create", "vault.manage", "system.settings.read"]),
    })
    const groups = [...new Set(items.map((item) => item.group))]
    expect(groups).toEqual(["Actions", "This project", "Projects", "Settings"])
    expect(items.find((item) => item.label === "New project")?.path).toBe("/projects?new=1")
    expect(items.find((item) => item.label === "Add provider key")?.path).toBe("/account/keys?add=1")
    expect(labels(items.filter((item) => item.group === "Projects"))).toEqual(["Alpha", "Beta", "All projects"])
    expect(labels(items.filter((item) => item.group === "Settings"))).toEqual([
      "Account", "Provider keys", "Provider catalog", "Quotas",
    ])
  })

  it("drops actions and pages the caller cannot open", () => {
    const items = buildCommandItems({ projects: [], project: null, systemAccess: systemAccessFixture([]) })
    expect(items.some((item) => item.group === "Actions")).toBe(false)
    expect(items.some((item) => item.group === "This project")).toBe(false)
    expect(labels(items)).toEqual(["All projects", "Account"])
  })

  it("offers Models and Storage (without retired Cache) to system.settings.write and matches keywords", () => {
    const items = buildCommandItems({ projects: [], project: null, systemAccess: systemAccessFixture(["system.settings.write"]) })
    expect(labels(items.filter((item) => item.group === "Settings"))).toEqual(["Account", "Models", "Storage", "Updates"])
    expect(items.find((item) => item.label === "Models")?.path).toBe("/system/models")
    expect(items.find((item) => item.label === "Storage")?.path).toBe("/system/storage")
    expect(labels(filterCommands(items, "reranker"))).toEqual(["Models"])
    expect(labels(filterCommands(items, "embedding decisions"))).toEqual(["Models"])
    expect(labels(filterCommands(items, "postgres"))).toEqual(["Storage"])
    expect(labels(filterCommands(items, "retrieval policy"))).toEqual(["Storage"])
    expect(labels(filterCommands(items, "otel traces"))).toEqual(["Storage"])
  })

  it("hides gated items while system access is unknown", () => {
    const items = buildCommandItems({ projects: [ALPHA], project: null, systemAccess: undefined })
    expect(labels(items)).toEqual(["Alpha", "All projects", "Account"])
  })
})

describe("filterCommands", () => {
  const items = buildCommandItems({
    projects: [ALPHA, BETA],
    project: null,
    systemAccess: systemAccessFixture(["project.create", "vault.manage"]),
  })

  it("returns every item for an empty query", () => {
    expect(filterCommands(items, "  ")).toHaveLength(items.length)
  })

  it("matches every word against label, group and hidden keywords", () => {
    expect(labels(filterCommands(items, "vault"))).toEqual(["Add provider key", "Provider keys"])
    expect(labels(filterCommands(items, "new create"))).toEqual(["New project"])
    expect(labels(filterCommands(items, "PROJECTS beta"))).toEqual(["Beta"])
    expect(filterCommands(items, "nothing-matches")).toEqual([])
  })
})
