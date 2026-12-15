import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { beforeEach, describe, expect, it, vi } from "vitest"
import { KEYLESS_AUTH_LABEL } from "@/domains/providers"
import type { VaultKey } from "@/domains/vault"
import { ApiError } from "@/shared/api/http"
import { KeyDialog } from "./KeyDialog"

const api = vi.hoisted(() => ({
  createVaultKey: vi.fn(),
  updateVaultKey: vi.fn(),
  rotateVaultKey: vi.fn(),
  startVaultOAuth: vi.fn(),
  pollVaultOAuth: vi.fn(),
}))
vi.mock("@/domains/vault", async (original) => ({ ...await original<typeof import("@/domains/vault")>(), ...api }))

const existingKey: VaultKey = {
  id: "k1",
  provider_type: "tavily",
  label: "Primary Tavily",
  auth_mode: "api_key",
  status: "active",
  generation: 4,
  created_at: "",
  capacity: { limit: 100, window_seconds: 60 },
  overcommit: true,
  contention_mode: "equal",
  pool_count: 1,
}

beforeEach(() => vi.resetAllMocks())

describe("KeyDialog", () => {
  it("marks both empty required fields and does not name a hidden limit", async () => {
    render(<KeyDialog mode="add" onClose={vi.fn()} onSaved={vi.fn()} />)
    expect(screen.getByLabelText("Label")).toHaveValue("Brave Search key")
    await userEvent.clear(screen.getByLabelText("Label"))
    await userEvent.click(screen.getByRole("button", { name: "Add key" }))
    expect(screen.getByLabelText("Label")).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByLabelText("Label")).toHaveAccessibleDescription("Enter a label")
    expect(screen.getByLabelText("API key")).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByLabelText("API key")).toHaveAccessibleDescription("Enter the API key")
    expect(screen.getAllByRole("alert")).toHaveLength(2)
    expect(screen.queryByText(/key limit/i)).not.toBeInTheDocument()
    expect(api.createVaultKey).not.toHaveBeenCalled()
  })

  it("preserves a typed secret while the user corrects the label", async () => {
    render(<KeyDialog mode="add" onClose={vi.fn()} onSaved={vi.fn()} />)
    await userEvent.clear(screen.getByLabelText("Label"))
    await userEvent.type(screen.getByLabelText("API key"), "secret")
    await userEvent.click(screen.getByRole("button", { name: "Add key" }))
    expect(screen.getByLabelText("API key")).toHaveValue("secret")
    await userEvent.type(screen.getByLabelText("Label"), "Main")
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Add key" }))
    await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ secret: "secret", capacity: null })))
  })

  it("accepts an empty optional limit when Advanced is open", async () => {
    render(<KeyDialog mode="add" onClose={vi.fn()} onSaved={vi.fn()} />)
    await userEvent.click(screen.getByRole("button", { name: "Advanced" }))
    await userEvent.type(screen.getByLabelText("Label"), "Main")
    await userEvent.type(screen.getByLabelText("API key"), "secret")
    await userEvent.click(screen.getByRole("button", { name: "Add key" }))
    await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ capacity: null })))
  })

  it("marks an invalid visible limit, then ignores it when Advanced closes", async () => {
    render(<KeyDialog mode="add" onClose={vi.fn()} onSaved={vi.fn()} />)
    await userEvent.click(screen.getByRole("button", { name: "Advanced" }))
    await userEvent.type(screen.getByLabelText("Key limit"), "0")
    await userEvent.type(screen.getByLabelText("Label"), "Main")
    await userEvent.type(screen.getByLabelText("API key"), "secret")
    await userEvent.click(screen.getByRole("button", { name: "Add key" }))
    expect(screen.getByLabelText("Key limit")).toHaveAccessibleDescription("Enter a positive whole number")
    expect(api.createVaultKey).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole("button", { name: "Advanced" }))
    expect(screen.queryByRole("alert")).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole("button", { name: "Add key" }))
    await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({ capacity: null })))
  })

  describe("KeyDialog keyless creation (TASK-000065 AC#2)", () => {
    it("saves a Keenable key without an API key secret", async () => {
      const user = userEvent.setup()
      const onSaved = vi.fn()
      render(<KeyDialog mode="add" onClose={vi.fn()} onSaved={onSaved} />)
      await user.click(screen.getByRole("combobox", { name: "Provider" }))
      await user.click(await screen.findByRole("option", { name: "Keenable" }))
      // The catalog always offers an Authentication combobox for Keenable;
      // choose its keyless mode and expect a secret-free save.
      await user.click(screen.getByRole("combobox", { name: "Authentication" }))
      await user.click(await screen.findByRole("option", { name: KEYLESS_AUTH_LABEL }))
      expect(screen.queryByLabelText("API key")).not.toBeInTheDocument()
      await user.clear(screen.getByLabelText("Label"))
      await user.type(screen.getByLabelText("Label"), "Keenable keyless")
      await user.click(screen.getByRole("button", { name: "Add key" }))
      await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledWith(expect.objectContaining({
        provider_type: "keenable", label: "Keenable keyless", auth_mode: "keyless",
      })))
      await waitFor(() => expect(onSaved).toHaveBeenCalled())
      expect(api.createVaultKey).toHaveBeenCalledTimes(1)
      expect(api.createVaultKey.mock.calls[0]?.[0]).not.toHaveProperty("secret")
    })
  })

  it("updates key settings including Advanced capacity and displays errors on failure", async () => {
    api.updateVaultKey.mockRejectedValueOnce(new ApiError(409, "duplicate", null)).mockResolvedValueOnce(existingKey)
    const user = userEvent.setup()
    const onSaved = vi.fn()
    render(<KeyDialog mode="settings" item={existingKey} onClose={vi.fn()} onSaved={onSaved} />)

    expect(screen.getByRole("dialog", { name: "Edit key" })).toBeInTheDocument()
    expect(screen.getByLabelText("Label")).toHaveValue("Primary Tavily")
    expect(screen.queryByLabelText("API key")).not.toBeInTheDocument()

    await user.clear(screen.getByLabelText("Label"))
    await user.type(screen.getByLabelText("Label"), "Renamed Tavily")
    await user.click(screen.getByRole("button", { name: "Advanced" }))
    await user.clear(screen.getByLabelText("Key limit"))
    await user.type(screen.getByLabelText("Key limit"), "240")
    await user.click(screen.getByRole("combobox", { name: "Rate unit" }))
    await user.click(await screen.findByRole("option", { name: "Per hour" }))
    await user.click(screen.getByRole("switch", { name: "Share spare capacity" }))
    await user.click(screen.getByRole("combobox", { name: "When projects compete" }))
    await user.click(await screen.findByRole("option", { name: "By project limit" }))

    await user.click(screen.getByRole("button", { name: "Save settings" }))
    expect(await screen.findByRole("alert")).toHaveTextContent("The project limits add up to more than the key limit. Turn on Share spare capacity or lower the limit")
    expect(onSaved).not.toHaveBeenCalled()

    await user.click(screen.getByRole("button", { name: "Save settings" }))
    await waitFor(() => expect(api.updateVaultKey).toHaveBeenLastCalledWith("k1", {
      label: "Renamed Tavily",
      capacity: { limit: 240, window_seconds: 3600 },
      overcommit: false,
      contention_mode: "ratio",
    }))
    expect(onSaved).toHaveBeenCalledTimes(1)
  })

  it("rotates a key secret with its generation and blocks an empty secret", async () => {
    api.rotateVaultKey.mockResolvedValue(existingKey)
    const user = userEvent.setup()
    const onSaved = vi.fn()
    render(<KeyDialog mode="rotate" item={existingKey} onClose={vi.fn()} onSaved={onSaved} />)

    expect(screen.getByText(/Enter the new API key/)).toBeInTheDocument()
    expect(screen.queryByLabelText("Label")).not.toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Advanced" })).not.toBeInTheDocument()

    await user.click(screen.getByRole("button", { name: "Rotate key" }))
    expect(screen.getByLabelText("API key")).toHaveAttribute("aria-invalid", "true")
    expect(api.rotateVaultKey).not.toHaveBeenCalled()

    await user.type(screen.getByLabelText("API key"), "rotated-secret")
    await user.click(screen.getByRole("button", { name: "Rotate key" }))
    await waitFor(() => expect(api.rotateVaultKey).toHaveBeenCalledWith("k1", 4, "rotated-secret"))
    expect(onSaved).toHaveBeenCalledTimes(1)
  })

  it("keeps a custom label and rebases unsupported auth modes when switching providers", async () => {
    const user = userEvent.setup()
    render(<KeyDialog mode="add" onClose={vi.fn()} onSaved={vi.fn()} />)

    await user.click(screen.getByRole("combobox", { name: "Provider" }))
    await user.click(await screen.findByRole("option", { name: "Keenable" }))
    await user.click(screen.getByRole("combobox", { name: "Authentication" }))
    await user.click(await screen.findByRole("option", { name: KEYLESS_AUTH_LABEL }))
    expect(screen.queryByLabelText("API key")).not.toBeInTheDocument()

    await user.clear(screen.getByLabelText("Label"))
    await user.type(screen.getByLabelText("Label"), "Custom label")

    await user.click(screen.getByRole("combobox", { name: "Provider" }))
    await user.click(await screen.findByRole("option", { name: "Exa" }))
    expect(screen.getByLabelText("Label")).toHaveValue("Custom label")
    expect(screen.getByLabelText("API key")).toBeInTheDocument()
  })

  it("adds a Parallel API key and offers the balance connection instead of an auth choice", async () => {
    const user = userEvent.setup()
    const onSaved = vi.fn()
    api.createVaultKey
      .mockResolvedValueOnce({ ...existingKey, id: "key-1", provider_type: "parallel", label: "Parallel key" })
      .mockResolvedValueOnce({ ...existingKey, id: "key-oauth", provider_type: "parallel", label: "Parallel key balance", auth_mode: "oauth" })
    api.startVaultOAuth.mockReturnValue(new Promise(() => undefined))
    render(<KeyDialog mode="add" onClose={vi.fn()} onSaved={onSaved} />)

    await user.click(screen.getByRole("combobox", { name: "Provider" }))
    await user.click(await screen.findByRole("option", { name: "Parallel" }))
    expect(screen.queryByRole("combobox", { name: "Authentication" })).not.toBeInTheDocument()
    expect(screen.getByRole("checkbox", { name: "Connect your Parallel account to show the balance" })).toBeChecked()
    await user.clear(screen.getByLabelText("Label"))
    await user.type(screen.getByLabelText("Label"), "Parallel key")
    await user.type(screen.getByLabelText("API key"), "par-secret")
    await user.click(screen.getByRole("button", { name: "Add key and connect" }))

    const connect = await screen.findByRole("dialog", { name: "Connect Parallel" })
    expect(api.createVaultKey).toHaveBeenNthCalledWith(1, expect.objectContaining({
      provider_type: "parallel", label: "Parallel key", auth_mode: "api_key", secret: "par-secret" }))
    expect(api.createVaultKey).toHaveBeenNthCalledWith(2, expect.objectContaining({
      provider_type: "parallel", label: "Parallel key balance", auth_mode: "oauth" }))
    expect(api.startVaultOAuth).toHaveBeenCalledWith("key-oauth")
    expect(onSaved).not.toHaveBeenCalled()
    await user.click(within(connect).getByRole("button", { name: "Cancel" }))
    expect(onSaved).toHaveBeenCalledTimes(1)
  })

  it("adds only the Parallel API key when the balance connection is turned off", async () => {
    const user = userEvent.setup()
    const onSaved = vi.fn()
    api.createVaultKey.mockResolvedValue({ ...existingKey, id: "key-1", provider_type: "parallel" })
    render(<KeyDialog mode="add" onClose={vi.fn()} onSaved={onSaved} />)

    await user.click(screen.getByRole("combobox", { name: "Provider" }))
    await user.click(await screen.findByRole("option", { name: "Parallel" }))
    await user.click(screen.getByRole("checkbox", { name: "Connect your Parallel account to show the balance" }))
    await user.type(screen.getByLabelText("API key"), "par-secret")
    await user.click(screen.getByRole("button", { name: "Add key" }))

    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1))
    expect(api.createVaultKey).toHaveBeenCalledTimes(1)
    expect(api.startVaultOAuth).not.toHaveBeenCalled()
  })

  it("fits the generated balance key label within 100 characters and surfaces creation failure", async () => {
    const user = userEvent.setup()
    const onSaved = vi.fn()
    const longLabel = "P".repeat(95)
    api.createVaultKey
      .mockResolvedValueOnce({ ...existingKey, id: "key-long", provider_type: "parallel", label: longLabel })
      .mockRejectedValueOnce(new ApiError(422, "Invalid request", null))
    render(<KeyDialog mode="add" onClose={vi.fn()} onSaved={onSaved} />)

    await user.click(screen.getByRole("combobox", { name: "Provider" }))
    await user.click(await screen.findByRole("option", { name: "Parallel" }))
    await user.clear(screen.getByLabelText("Label"))
    await user.type(screen.getByLabelText("Label"), longLabel)
    await user.type(screen.getByLabelText("API key"), "par-secret")
    await user.click(screen.getByRole("button", { name: "Add key and connect" }))

    await waitFor(() => expect(api.createVaultKey).toHaveBeenCalledTimes(2))
    const balancePayload = api.createVaultKey.mock.calls[1]?.[0] as { label: string }
    expect(balancePayload.label.length).toBeLessThanOrEqual(100)
    expect(onSaved).not.toHaveBeenCalled()
  })

  it("does not restart the OAuth device flow when the parent re-renders with a new onSaved", async () => {
    const user = userEvent.setup()
    api.createVaultKey
      .mockResolvedValueOnce({ ...existingKey, id: "key-1", provider_type: "parallel", label: "Parallel key" })
      .mockResolvedValueOnce({ ...existingKey, id: "key-oauth", provider_type: "parallel", label: "Parallel key balance", auth_mode: "oauth" })
    api.startVaultOAuth.mockResolvedValue({ user_code: "ABCD-EFGH", verification_uri: "https://example.com", interval: 5, expires_in: 600 })
    const view = render(<KeyDialog mode="add" onClose={vi.fn()} onSaved={() => undefined} />)

    await user.click(screen.getByRole("combobox", { name: "Provider" }))
    await user.click(await screen.findByRole("option", { name: "Parallel" }))
    await user.type(screen.getByLabelText("API key"), "par-secret")
    await user.click(screen.getByRole("button", { name: "Add key and connect" }))
    await screen.findByRole("dialog", { name: "Connect Parallel" })

    view.rerender(<KeyDialog mode="add" onClose={vi.fn()} onSaved={() => undefined} />)
    await waitFor(() => expect(api.startVaultOAuth).toHaveBeenCalled())
    expect(api.startVaultOAuth).toHaveBeenCalledTimes(1)
  })
})
