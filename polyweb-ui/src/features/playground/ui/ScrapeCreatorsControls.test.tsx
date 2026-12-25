import { describe, expect, it, vi } from "vitest"
import { render, screen } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { MemoryRouter } from "react-router"
import {
  computeScrapeCreatorsCost,
  createScrapeCreatorsDraft,
  DEFAULT_SCRAPECREATORS_POLICY,
  setDraftFilter,
  setDraftResource,
} from "../model/scrapecreatorsDraft"
import type { PlaygroundController } from "../model/usePlaygroundController"
import { ScrapeCreatorsControls } from "./ScrapeCreatorsControls"

function makeController(overrides: Partial<PlaygroundController> = {}): PlaygroundController {
  const scDraft = overrides.scDraft ?? createScrapeCreatorsDraft("search")
  const scPolicy = overrides.scPolicy ?? DEFAULT_SCRAPECREATORS_POLICY
  const scCost = overrides.scCost ?? computeScrapeCreatorsCost(scDraft, scPolicy)
  return {
    projectId: "proj-1",
    selectedProviderId: "scrapecreators",
    canManageSettings: true,
    scDraft,
    scPolicy,
    scCost,
    scSubmitBlocked: scCost.requiresPaidOptIn && !scDraft.paidOptInConfirmed,
    setScPlatform: vi.fn(),
    setScResource: vi.fn(),
    setScFilter: vi.fn(),
    setScCursor: vi.fn(),
    setScPage: vi.fn(),
    setScCacheMaxAge: vi.fn(),
    setScRoutingMode: vi.fn(),
    setScAllowFallback: vi.fn(),
    setScPaidOptInConfirmed: vi.fn(),
    ...overrides,
  } as PlaygroundController
}

describe("ScrapeCreatorsControls", () => {
  it("renders nothing when another provider is selected", () => {
    const { container } = render(
      <MemoryRouter>
        <ScrapeCreatorsControls controller={makeController({ selectedProviderId: "brave" })} />
      </MemoryRouter>,
    )
    expect(container.firstChild).toBeNull()
  })

  it("shows max credits before send, policy warnings, and requires deliberate paid opt-in on 25-credit company_ads", async () => {
    const user = userEvent.setup()
    const setScPaidOptInConfirmed = vi.fn()
    const setScPlatform = vi.fn()
    let scDraft = setDraftResource(createScrapeCreatorsDraft("search"), "company_ads")
    scDraft = setDraftFilter(scDraft, "get_ad_details", true)

    render(
      <MemoryRouter>
        <ScrapeCreatorsControls
          controller={makeController({ scDraft, setScPaidOptInConfirmed, setScPlatform })}
        />
      </MemoryRouter>,
    )

    expect(screen.getByTestId("scrapecreators-cost-bar")).toHaveTextContent("25 credits (~$0.0470)")
    expect(screen.getByText("Multi-credit")).toBeInTheDocument()
    expect(screen.getByRole("link", { name: /Project Settings → ScrapeCreators/i })).toHaveAttribute(
      "href",
      "/p/proj-1/settings?tab=scrapecreators",
    )

    const optIn = screen.getByRole("checkbox", { name: /Confirm paid operation \(up to 25 credits/i })
    expect(optIn).not.toBeChecked()
    await user.click(optIn)
    expect(setScPaidOptInConfirmed).toHaveBeenCalledWith(true)

    await user.click(screen.getByRole("combobox", { name: "ScrapeCreators platform" }))
    await user.click(screen.getByRole("option", { name: "TikTok" }))
    expect(setScPlatform).toHaveBeenCalledWith("tiktok")
  })

  it("hides the settings link for non-admin members and omits raw option slugs", () => {
    const scDraft = setDraftResource(createScrapeCreatorsDraft("fetch"), "transcript")
    render(
      <MemoryRouter>
        <ScrapeCreatorsControls
          controller={makeController({ scDraft, canManageSettings: false })}
        />
      </MemoryRouter>,
    )

    expect(screen.queryByRole("link", { name: /Project Settings/i })).toBeNull()
    expect(screen.getByText(/Ask a project admin to update Project Settings → ScrapeCreators/i)).toBeInTheDocument()
    expect(screen.queryByText(/allow_long_transcription/i)).toBeNull()
  })
})
