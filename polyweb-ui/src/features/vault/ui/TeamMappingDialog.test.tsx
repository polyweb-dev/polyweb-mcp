import { beforeEach, describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { ApiError } from "@/shared/api/http"
import type { VaultKey } from "@/domains/vault"
import { TeamMappingDialog } from "./TeamMappingDialog"

const api = vi.hoisted(() => ({
  listVaultTeams: vi.fn(),
  createVaultTeam: vi.fn(),
  linkVaultKeyTeam: vi.fn(),
  unlinkVaultKeyTeam: vi.fn(),
}))

vi.mock("@/domains/vault", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/domains/vault")>()),
  ...api,
}))

const scKey: VaultKey = {
  id: "sc-key-1",
  provider_type: "scrapecreators",
  label: "SC Primary",
  auth_mode: "api_key",
  status: "active",
  generation: 1,
  created_at: "2026-09-06T00:00:00Z",
  capacity: null,
  overcommit: true,
  contention_mode: "equal",
  pool_count: 1,
  team_pool_id: null,
  team_pool_label: null,
}

beforeEach(() => {
  vi.resetAllMocks()
  api.listVaultTeams.mockResolvedValue([
    { id: "team-a", provider_type: "scrapecreators", pool_key: "sc-team-alpha", label: "Team Alpha", credential_ids: [] },
  ])
})

describe("TeamMappingDialog", () => {
  it("creates a new team and links the key explicitly", async () => {
    const onSaved = vi.fn()
    api.createVaultTeam.mockResolvedValue({
      id: "team-b",
      provider_type: "scrapecreators",
      pool_key: "sc-team-beta",
      label: "Team Beta",
      credential_ids: [],
    })
    api.linkVaultKeyTeam.mockResolvedValue({ ...scKey, team_pool_id: "team-b", team_pool_label: "Team Beta" })

    const user = userEvent.setup()
    render(<TeamMappingDialog item={scKey} onClose={vi.fn()} onSaved={onSaved} />)

    const dialog = await screen.findByRole("dialog", { name: "Team mapping · SC Primary" })
    await user.click(await within(dialog).findByRole("combobox", { name: "Team" }))
    await user.click(await screen.findByRole("option", { name: "Create a new team…" }))
    await user.type(within(dialog).getByLabelText("New team name"), "Team Beta")
    await user.click(within(dialog).getByRole("button", { name: "Save team" }))

    await waitFor(() => expect(api.createVaultTeam).toHaveBeenCalledWith("Team Beta", "scrapecreators"))
    expect(api.linkVaultKeyTeam).toHaveBeenCalledWith("sc-key-1", "team-b")
    expect(onSaved).toHaveBeenCalledWith("Team mapping saved")
  })

  it("unlinks an existing team mapping when requested", async () => {
    const onSaved = vi.fn()
    api.unlinkVaultKeyTeam.mockResolvedValue({ ...scKey, team_pool_id: null, team_pool_label: null })

    const user = userEvent.setup()
    render(
      <TeamMappingDialog
        item={{ ...scKey, team_pool_id: "team-a", team_pool_label: "Team Alpha" }}
        onClose={vi.fn()}
        onSaved={onSaved}
      />,
    )

    const dialog = await screen.findByRole("dialog", { name: "Team mapping · SC Primary" })
    await within(dialog).findByRole("combobox", { name: "Team" })
    await user.click(within(dialog).getByRole("button", { name: "Remove from team" }))

    await waitFor(() => expect(api.unlinkVaultKeyTeam).toHaveBeenCalledWith("sc-key-1"))
    expect(onSaved).toHaveBeenCalledWith("Removed from team")
  })

  it("shows a permission alert when the server rejects non-admin team mutations with 403", async () => {
    api.linkVaultKeyTeam.mockRejectedValue(new ApiError(403, "Forbidden", null))
    const user = userEvent.setup()
    render(<TeamMappingDialog item={scKey} onClose={vi.fn()} onSaved={vi.fn()} />)

    const dialog = await screen.findByRole("dialog", { name: "Team mapping · SC Primary" })
    await within(dialog).findByRole("combobox", { name: "Team" })
    await user.click(within(dialog).getByRole("button", { name: "Save team" }))

    expect(await within(dialog).findByRole("alert")).toHaveTextContent(/system pool management permission/i)
  })
})
