import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { Modal } from "@/shared/ui/Modal"
import { TooltipProvider } from "@/shared/ui/tooltip"
import { TraceCopyLinkButton } from "./TraceCopyLinkButton"

const scope = vi.hoisted(() => ({ value: null as { projectId: string } | null }))
vi.mock("@/domains/projects", () => ({ useProjectScopeOptional: () => scope.value }))

afterEach(() => { scope.value = null })

describe("TraceCopyLinkButton", () => {
  it("renders nothing outside a project", () => {
    const { container } = render(<TraceCopyLinkButton traceId="t-1" />)
    expect(container).toBeEmptyDOMElement()
  })

  it("copies the Activity link of the trace and announces it", async () => {
    scope.value = { projectId: "p 1" }
    const user = userEvent.setup()
    const writeText = vi.fn(async () => {})
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true })
    render(<TooltipProvider><TraceCopyLinkButton traceId="t/2" /></TooltipProvider>)
    await user.click(screen.getByRole("button", { name: "Copy link" }))
    expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/p/p%201/activity?trace=t%2F2`)
    expect(await screen.findByRole("button", { name: "Link copied" })).toBeInTheDocument()
    expect(screen.getByRole("status")).toHaveTextContent("Trace link copied")
  })

  it("repro #246: lets a single Escape close the containing modal right after clicking Copy link", async () => {
    scope.value = { projectId: "p 1" }
    const user = userEvent.setup()
    const onClose = vi.fn()
    const writeText = vi.fn(async () => {})
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true })
    render(
      <TooltipProvider delay={0}>
        <Modal isOpen onClose={onClose} title="Trace detail">
          <TraceCopyLinkButton traceId="t/2" />
        </Modal>
      </TooltipProvider>
    )
    const button = screen.getByRole("button", { name: "Copy link" })
    await user.hover(button)
    await user.click(button)
    expect(await screen.findByText(/Link copied for teammates in this project/)).toBeInTheDocument()
    await user.keyboard("{Escape}")
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})
