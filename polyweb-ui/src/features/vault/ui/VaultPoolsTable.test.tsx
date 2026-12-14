import { describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import type { KeyPool, VaultKey, VaultProject } from "@/domains/vault"
import { KeyRows } from "./KeyRows"
import { VaultPoolsTable } from "./VaultPoolsTable"

const UNAVAILABLE_UUID = "5787647c-2972-4bd2-b8e7-9efdb007be5c"
const ALPHA_UUID = "11111111-1111-4111-8111-111111111111"

const PROJECTS: VaultProject[] = [
  { id: ALPHA_UUID, name: "Alpha - Shared team", available_providers: ["tavily"] },
]

function makePool(overrides: Partial<KeyPool> = {}): KeyPool {
  return {
    id: "pool-1",
    credential_id: "key-1",
    provider_type: "tavily",
    label: "dev-tavily-keyless",
    project_id: UNAVAILABLE_UUID,
    rate: { limit: 60, window_seconds: 60 },
    budget: null,
    budget_used_usd: 0,
    operations: ["search", "fetch"],
    operation_limits: null,
    ...overrides,
  }
}

const VAULT_KEY: VaultKey = {
  id: "key-1",
  provider_type: "tavily",
  label: "dev-tavily-keyless",
  auth_mode: "keyless",
  status: "active",
  generation: 1,
  created_at: "2026-01-01T00:00:00Z",
  capacity: null,
  overcommit: true,
  contention_mode: "equal",
  pool_count: 1,
}

describe("VaultPoolsTable", () => {
  it("displays a neutral unavailable label instead of a raw project UUID", () => {
    const { container } = render(
      <table>
        <tbody>
          <VaultPoolsTable pools={[makePool()]} projects={PROJECTS} onAction={vi.fn()} />
        </tbody>
      </table>
    )

    expect(screen.getByText("Unavailable project")).toBeInTheDocument()
    expect(container.textContent).not.toContain(UNAVAILABLE_UUID)
  })

  it("displays the authorized project name when available", () => {
    const { container } = render(
      <table>
        <tbody>
          <VaultPoolsTable
            pools={[makePool({ project_id: ALPHA_UUID })]}
            projects={PROJECTS}
            onAction={vi.fn()}
          />
        </tbody>
      </table>
    )

    expect(screen.getByText("Alpha - Shared team")).toBeInTheDocument()
    expect(container.textContent).not.toContain(ALPHA_UUID)
  })

  it("uses the neutral unavailable label in collapsed KeyRows without exposing a UUID", () => {
    const { container } = render(
      <table>
        <tbody>
          <KeyRows
            row={{ key: VAULT_KEY, pools: [makePool()], oauth: null }}
            open={false}
            projects={PROJECTS}
            actions={[{ key: "edit", label: "Edit key", onSelect: vi.fn() }]}
            onToggle={vi.fn()}
            onPool={vi.fn()}
          />
        </tbody>
      </table>
    )

    expect(screen.getByText("Unavailable project")).toBeInTheDocument()
    expect(container.textContent).not.toContain(UNAVAILABLE_UUID)
  })
})
