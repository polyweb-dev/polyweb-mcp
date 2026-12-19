import { describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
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
  it("hides generated pool names, keeps edited ones, and mutes an unavailable project", () => {
    render(
      <table>
        <tbody>
          <VaultPoolsTable
            pools={[
              makePool({ id: "a", label: "Tavily · Alpha - Shared team", project_id: ALPHA_UUID }),
              makePool({ id: "b", label: "Tavily keyless", project_id: ALPHA_UUID }),
              makePool({ id: "c", label: "Night batch", project_id: ALPHA_UUID }),
              makePool({ id: "d", label: "Tavily", project_id: UNAVAILABLE_UUID }),
            ]}
            projects={PROJECTS}
            onAction={vi.fn()}
          />
        </tbody>
      </table>
    )

    expect(screen.queryByText("Tavily · Alpha - Shared team")).not.toBeInTheDocument()
    expect(screen.queryByText("Tavily keyless")).not.toBeInTheDocument()
    expect(screen.getByText("Night batch")).toBeInTheDocument()
    expect(screen.getByText("Unavailable project")).toHaveClass("text-[var(--muted)]")
    expect(screen.getByText("Unavailable project")).not.toHaveClass("font-medium")
  })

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

  it("repro #252: sorts project names alphabetically in the KeyRows Used by summary", () => {
    const gammaId = "22222222-2222-4222-8222-222222222222"
    render(
      <table>
        <tbody>
          <KeyRows
            row={{
              key: VAULT_KEY,
              pools: [
                makePool({ id: "pool-gamma", project_id: gammaId, label: "Gamma - Admins only" }),
                makePool({ id: "pool-alpha", project_id: ALPHA_UUID, label: "Alpha - Shared team" }),
              ],
              oauth: null,
            }}
            open={false}
            projects={[
              { id: ALPHA_UUID, name: "Alpha - Shared team", available_providers: ["tavily"] },
              { id: gammaId, name: "Gamma - Admins only", available_providers: ["tavily"] },
            ]}
            actions={[{ key: "edit", label: "Edit key", onSelect: vi.fn() }]}
            onToggle={vi.fn()}
            onPool={vi.fn()}
          />
        </tbody>
      </table>
    )

    expect(screen.getByRole("button", { name: "Alpha - Shared team, Gamma - Admins only" })).toBeInTheDocument()
  })

  it("repro #252: uses plain language instead of 'Delete pool' in expanded project-usage row actions", async () => {
    const user = userEvent.setup()
    render(
      <table>
        <tbody>
          <VaultPoolsTable pools={[makePool({ project_id: ALPHA_UUID, label: "Alpha - Shared team" })]} projects={PROJECTS} onAction={vi.fn()} />
        </tbody>
      </table>
    )

    await user.click(screen.getByRole("button", { name: "Actions for Alpha - Shared team" }))
    const items = screen.getAllByRole("button").map((btn) => btn.textContent ?? "")
    expect(items.join(" ")).not.toMatch(/\bpool\b/i)
  })
})
