import { describe, expect, it, vi } from "vitest"
import { fireEvent, render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { SecretSlot, type SecretSlotProps } from "./SecretSlot"

const props = (over: Partial<SecretSlotProps> = {}): SecretSlotProps => ({
  id: "slot", label: "API key", configured: false, value: "", clear: false, disabled: false, onChange: vi.fn(), onClearChange: vi.fn(), ...over,
})

describe("SecretSlot", () => {
  it("is a masked write-only input that password managers ignore", async () => {
    const onChange = vi.fn()
    render(<SecretSlot {...props({ onChange, hint: "Kept in the vault" })} />)
    const input = screen.getByLabelText("API key")
    expect(input).toHaveAttribute("type", "password")
    expect(input).toHaveAttribute("autocomplete", "off")
    expect(input).toHaveAttribute("data-1p-ignore", "true")
    expect(input).toHaveAttribute("data-lpignore", "true")
    expect(input).toHaveAttribute("placeholder", "Optional API key")
    expect(input).toHaveAccessibleDescription("Kept in the vault")
    await userEvent.type(input, "k")
    expect(onChange).toHaveBeenCalledWith("k")
  })

  it("renders a multi-line text area that keeps every line", () => {
    const onChange = vi.fn()
    render(<SecretSlot {...props({ label: "Auth headers", noun: "headers", multiline: true, onChange })} />)
    const area = screen.getByLabelText("Auth headers")
    expect(area.tagName).toBe("TEXTAREA")
    expect(area).toHaveAttribute("rows", "3")
    expect(area).toHaveAttribute("autocorrect", "off")
    expect(area).toHaveAttribute("autocapitalize", "off")
    expect(area).toHaveAttribute("spellcheck", "false")
    expect(area).toHaveAttribute("data-1p-ignore", "true")
    expect(area).toHaveAttribute("placeholder", "Optional headers")
    fireEvent.change(area, { target: { value: "X-Org: acme\nX-Env: prod" } })
    expect(onChange).toHaveBeenCalledWith("X-Org: acme\nX-Env: prod")
  })

  it("offers rotation and a clear checkbox named after the noun once a secret is stored", async () => {
    const onClearChange = vi.fn()
    const { rerender } = render(<SecretSlot {...props({ configured: true, noun: "password", label: "Password", onClearChange })} />)
    expect(screen.getByText("Stored in vault")).toBeInTheDocument()
    expect(screen.getByLabelText("Password")).toHaveAttribute("placeholder", "Enter a new password to rotate")
    await userEvent.click(screen.getByRole("checkbox", { name: "Clear stored password on save" }))
    expect(onClearChange).toHaveBeenCalledWith(true)

    rerender(<SecretSlot {...props({ configured: true, noun: "password", label: "Password", clear: true })} />)
    expect(screen.getByText("Will clear on save")).toBeInTheDocument()
    expect(screen.getByLabelText("Password")).toBeDisabled()
  })

  it("stays read-only with the locked note and no clear checkbox", () => {
    render(<SecretSlot {...props({ configured: true, value: "typed", hint: "Hint", lockedNote: "Only owners manage keys" })} />)
    const input = screen.getByLabelText("API key")
    expect(input).toBeDisabled()
    expect(input).toHaveValue("")
    expect(input).toHaveAttribute("placeholder", "Stored key in use")
    expect(screen.getByText("Only owners manage keys")).toBeInTheDocument()
    expect(screen.queryByText("Hint")).toBeNull()
    expect(screen.queryByRole("checkbox")).toBeNull()
  })

  it("shows a validation error in place of the hint and marks the slot invalid", () => {
    render(<SecretSlot {...props({ hint: "Hint", error: "Use one header per line" })} />)
    const input = screen.getByLabelText("API key")
    expect(input).toHaveAttribute("aria-invalid", "true")
    expect(input).toHaveAccessibleDescription("Use one header per line")
    expect(screen.queryByText("Hint")).toBeNull()
  })
})
