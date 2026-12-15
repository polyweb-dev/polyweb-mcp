import { afterEach, describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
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
})
