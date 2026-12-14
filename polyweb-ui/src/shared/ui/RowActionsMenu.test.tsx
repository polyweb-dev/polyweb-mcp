import { describe, expect, it, vi } from "vitest"
import { render, screen, waitFor, within } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { RowActionsMenu } from "./RowActionsMenu"

describe("RowActionsMenu", () => {
  it("names the popover dialog, focuses the first enabled action, supports Arrow/Home/End, and returns focus on Escape", async () => {
    const user = userEvent.setup()
    const onEdit = vi.fn()
    const onDelete = vi.fn()

    render(
      <RowActionsMenu
        label="Actions for dev-exa"
        actions={[
          { key: "disabled", label: "Unavailable action", disabled: true, onSelect: vi.fn() },
          { key: "edit", label: "Edit pool", onSelect: onEdit },
          { key: "delete", label: "Delete pool", danger: true, onSelect: onDelete },
        ]}
      />
    )

    const trigger = screen.getByRole("button", { name: "Actions for dev-exa" })
    await user.click(trigger)

    const dialog = await screen.findByRole("dialog", { name: "Actions for dev-exa" })
    const editBtn = within(dialog).getByRole("button", { name: "Edit pool" })
    const deleteBtn = within(dialog).getByRole("button", { name: "Delete pool" })

    await waitFor(() => expect(editBtn).toHaveFocus())

    await user.keyboard("{ArrowDown}")
    expect(deleteBtn).toHaveFocus()

    await user.keyboard("{ArrowDown}")
    expect(editBtn).toHaveFocus()

    await user.keyboard("{End}")
    expect(deleteBtn).toHaveFocus()

    await user.keyboard("{Home}")
    expect(editBtn).toHaveFocus()

    await user.keyboard("{Escape}")
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Actions for dev-exa" })).toBeNull())
    expect(trigger).toHaveFocus()
  })
})
