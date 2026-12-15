import { render, screen, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { describe, expect, it, vi } from "vitest"
import { decodeProviderTypeView } from "@/domains/providers/api/credentialsWire"
import { ProvidersWithoutCapacity } from "./ProvidersWithoutCapacity"

const providers = ["you", "exa", "brave"].map((provider_type) => {
  const provider = decodeProviderTypeView({ provider_type })
  if (!provider) throw new Error("Missing provider fixture")
  return provider
})

describe("ProvidersWithoutCapacity", () => {
  it("sorts the list by display name and sets a provider up from its row", async () => {
    const add = vi.fn()
    render(<ProvidersWithoutCapacity providers={providers} isOwner onAdd={add} />)
    expect(screen.getByRole("heading", { name: "Add a provider" })).toBeInTheDocument()
    const table = screen.getByRole("table", { name: "Add a provider" })
    const rows = within(table).getAllByRole("row")
    expect(rows.map((row) => row.querySelector("td")?.textContent)).toEqual(["Brave Search", "Exa", "You.com"])
    expect(within(rows[0] as HTMLElement).getByRole("button", { name: "Set up Brave Search" })).toHaveTextContent("Set up")
    await userEvent.click(screen.getByRole("button", { name: "Set up Brave Search" }))
    expect(add).toHaveBeenCalledExactlyOnceWith("brave")
    expect(providers.map((provider) => provider.providerType)).toEqual(["you", "exa", "brave"])
  })

  it("puts free providers first and says what each provider offers", () => {
    const keyless = decodeProviderTypeView({ provider_type: "keenable" })
    if (!keyless) throw new Error("Missing provider fixture")
    render(<ProvidersWithoutCapacity providers={[...providers, keyless]} isOwner onAdd={vi.fn()} />)
    const [first] = within(screen.getByRole("table", { name: "Add a provider" })).getAllByRole("row")
    expect(first).toHaveTextContent("Keenable")
    expect(within(first as HTMLElement).getByText("Free tier, no key needed")).toBeInTheDocument()
    expect(screen.getAllByText(/^(Search and fetch|Search only|Fetch only)$/)).toHaveLength(4)
  })

  it("shows no actions for a viewer and omits an empty section", () => {
    const { rerender } = render(<ProvidersWithoutCapacity providers={providers} isOwner={false} onAdd={vi.fn()} />)
    expect(screen.queryByRole("button")).toBeNull()
    expect(screen.getAllByText("The provider owner can set this up")).toHaveLength(3)
    rerender(<ProvidersWithoutCapacity providers={[]} isOwner onAdd={vi.fn()} />)
    expect(screen.queryByRole("table")).toBeNull()
  })

  it("respects system_enabled_operations when describing what a provider offers", () => {
    const searchOnlyExa = decodeProviderTypeView({
      provider_type: "exa",
      capability: ["search", "fetch"],
      system_enabled_operations: ["search"],
    })
    if (!searchOnlyExa) throw new Error("Missing provider fixture")
    render(<ProvidersWithoutCapacity providers={[searchOnlyExa]} isOwner onAdd={vi.fn()} />)
    expect(screen.getByText("Search only")).toBeInTheDocument()
    expect(screen.queryByText("Search and fetch")).toBeNull()
  })
})
