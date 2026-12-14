import { describe, expect, it, vi } from "vitest"
import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { apiKeyFixture } from "@/test/accessFixtures"
import type { ProjectApiKeysController } from "../model/useProjectApiKeysController"
import { ApiKeysTable } from "./ApiKeysTable"

const CREATOR = "11111111-1111-4111-8111-111111111111"
const OTHER_CREATOR = "22222222-2222-4222-8222-222222222222"

function controllerStub(overrides: Partial<ProjectApiKeysController> = {}): ProjectApiKeysController {
  return {
    keys: { status: "ready", data: [], reload: vi.fn(async () => []) },
    identitiesByUserId: null,
    pending: false,
    message: null,
    showMessage: vi.fn(),
    revealedKey: null,
    dismissReveal: vi.fn(),
    issue: vi.fn(async () => true),
    rotate: vi.fn(async () => true),
    revoke: vi.fn(async () => {}),
    confirmingRevokeId: null,
    requestRevoke: vi.fn(),
    rotatingKey: null,
    openRotate: vi.fn(),
    ...overrides,
  }
}

describe("ApiKeysTable", () => {
  it("keeps the labelled table with an empty-state row when there are no keys", () => {
    render(<ApiKeysTable keys={[]} controller={controllerStub()} archived={false} />)
    const table = screen.getByRole("table", { name: "API keys" })
    expect(within(table).getByText("No keys yet")).toBeInTheDocument()
  })

  it("shows the creator display name when identities carry a saved profile", () => {
    const keys = [apiKeyFixture({ id: "a", label: "Named", created_by: CREATOR })]
    render(
      <ApiKeysTable
        keys={keys}
        controller={controllerStub({
          identitiesByUserId: new Map([
            [CREATOR, { username: "ada", first_name: "Ada", last_name: "Lovelace" }],
          ]),
        })}
        archived={false}
      />
    )
    expect(screen.getByText("Ada Lovelace")).toBeInTheDocument()
  })

  it("shows two creators who share one personal name by name only, never an email", () => {
    const keys = [
      apiKeyFixture({ id: "a", label: "First", created_at: "2026-09-01T00:00:00Z", created_by: CREATOR }),
      apiKeyFixture({ id: "b", label: "Second", created_at: "2026-10-01T00:00:00Z", created_by: OTHER_CREATOR }),
    ]
    const { container } = render(
      <ApiKeysTable
        keys={keys}
        controller={controllerStub({
          identitiesByUserId: new Map([
            [CREATOR, { first_name: "Ada", last_name: "Lovelace" }],
            [OTHER_CREATOR, { first_name: "Ada", last_name: "Lovelace" }],
          ]),
        })}
        archived={false}
      />
    )
    expect(screen.getAllByText("Ada Lovelace")).toHaveLength(2)
    const rows = screen.getAllByRole("row")
    expect(within(rows[1]).getByText("Ada Lovelace")).toHaveAttribute("title", "Ada Lovelace")
    expect(within(rows[2]).getByText("Ada Lovelace")).toHaveAttribute("title", "Ada Lovelace")
    expect(container.innerHTML).not.toContain("@")
  })

  it("shows Unknown user for a creator without a name or username", () => {
    const keys = [apiKeyFixture({ id: "a", label: "Nameless", created_by: CREATOR })]
    const { container } = render(
      <ApiKeysTable
        keys={keys}
        controller={controllerStub({
          // A stray email on the object is not part of the profile and is never read.
          identitiesByUserId: new Map([[CREATOR, { email: "ghost@example.com" } as object]]),
        })}
        archived={false}
      />
    )
    expect(screen.getByText("Unknown user")).toBeInTheDocument()
    expect(container.innerHTML).not.toContain("ghost@example.com")
  })

  it("shows You for nameless self, keeps named self unchanged, and shows Unknown user for nameless other", () => {
    const keys = [
      apiKeyFixture({ id: "self-nameless", label: "Self Nameless", created_at: "2026-10-03T00:00:00Z", created_by: CREATOR }),
      apiKeyFixture({ id: "other-nameless", label: "Other Nameless", created_at: "2026-10-02T00:00:00Z", created_by: OTHER_CREATOR }),
    ]
    const { container, rerender } = render(
      <ApiKeysTable
        keys={keys}
        controller={controllerStub({
          accountId: CREATOR,
          identitiesByUserId: new Map([
            [CREATOR, { email: "self@example.com" } as object],
            [OTHER_CREATOR, { email: "other@example.com" } as object],
          ]),
        })}
        archived={false}
      />
    )
    const rows = screen.getAllByRole("row")
    expect(within(rows[1]).getByText("You")).toHaveAttribute("title", "You")
    expect(within(rows[2]).getByText("Unknown user")).toHaveAttribute("title", "Unknown user")
    expect(container.innerHTML).not.toContain("@example.com")

    rerender(
      <ApiKeysTable
        keys={[keys[0]]}
        controller={controllerStub({
          accountId: CREATOR,
          identitiesByUserId: new Map([[CREATOR, { username: "admin1" }]]),
        })}
        archived={false}
      />
    )
    expect(screen.getByText("admin1")).toHaveAttribute("title", "admin1")
  })

  it("renders every column, newest first, with the creator display name", () => {
    const keys = [
      apiKeyFixture({ id: "a", label: "Older", created_at: "2026-09-01T00:00:00Z", expires_at: null }),
      apiKeyFixture({ id: "b", label: "Newer", created_at: "2026-10-01T00:00:00Z", scopes: ["fetch.execute"], created_by: CREATOR }),
    ]
    render(
      <ApiKeysTable
        keys={keys}
        controller={controllerStub({ identitiesByUserId: new Map([[CREATOR, { first_name: "Lead", last_name: "Admin" }]]) })}
        archived={false}
      />
    )
    const rows = screen.getAllByRole("row")
    expect(rows[1]).toHaveTextContent("Newer")
    expect(rows[1]).toHaveTextContent("fs_live_abcd")
    expect(rows[1]).toHaveTextContent(/fetch/i)
    expect(rows[1]).toHaveTextContent("Lead Admin")
    expect(rows[1].textContent).not.toContain("@")
    expect(rows[1]).toHaveTextContent("Never")
    expect(rows[2]).toHaveTextContent("Older")
    expect(rows[2]).toHaveTextContent(/search.*fetch/i)
    expect(rows[2]).toHaveTextContent("No expiration")
  })

  it("hides Rotate for an archived project and for an already-rotated key", async () => {
    const user = userEvent.setup()
    const keys = [
      apiKeyFixture({ id: "old", label: "Old" }),
      apiKeyFixture({ id: "new", label: "New", rotated_from_id: "old", created_at: "2026-10-09T00:00:00Z" }),
    ]
    const { unmount } = render(<ApiKeysTable keys={keys} controller={controllerStub()} archived={false} />)

    await user.click(screen.getByRole("button", { name: "Actions for Old" }))
    expect(screen.queryByRole("button", { name: "Rotate key" })).toBeNull()
    expect(screen.getByRole("button", { name: "Revoke key" })).toBeInTheDocument()
    await user.keyboard("{Escape}")

    await user.click(screen.getByRole("button", { name: "Actions for New" }))
    expect(screen.getByRole("button", { name: "Rotate key" })).toBeInTheDocument()
    await user.keyboard("{Escape}")
    unmount()

    render(<ApiKeysTable keys={keys} controller={controllerStub()} archived />)
    await user.click(screen.getByRole("button", { name: "Actions for New" }))
    expect(screen.queryByRole("button", { name: "Rotate key" })).toBeNull()
    expect(screen.getByRole("button", { name: "Revoke key" })).toBeInTheDocument()
  })
})
