import { afterEach, describe, expect, it, vi } from "vitest"
import { screen, within } from "@testing-library/react"
import { NavList } from "@/app/layout/SidebarNavList"
import { renderAuthenticated } from "@/test/renderAuthenticated"
import { adminAccountFixture } from "@/test/authFixtures"
import {
  SETTINGS_READER_PERMISSIONS,
  SYSTEM_ADMIN_PERMISSIONS,
} from "@/test/accessFixtures"

const ADMIN_LABELS = [
  "Account",
  "Provider keys",
  "Provider catalog",
  "Quotas",
  "Models",
  "Storage",
  "Updates",
]

const ADMIN_HREFS = [
  "/account",
  "/account/keys",
  "/system/providers",
  "/system/quotas",
  "/system/models",
  "/system/storage",
  "/system/updates",
]

function navLinks(): HTMLElement[] {
  return within(
    screen.getByRole("navigation", { name: "Settings" })
  ).getAllByRole("link")
}

function ariaLabels(links: HTMLElement[]): Array<string | null> {
  return links.map((link) => link.getAttribute("aria-label"))
}

function renderNav(systemPermissions: readonly string[] | undefined, collapsed = false) {
  return renderAuthenticated(<NavList collapsed={collapsed} attention={0} />, {
    account: adminAccountFixture(),
    ...(systemPermissions === undefined ? {} : { systemPermissions }),
  })
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe("NavList permission filter", () => {
  it("shows Keys and pools only when vault.manage is present", () => {
    const view = renderNav(["vault.manage"])
    expect(screen.getByRole("link", { name: "Provider keys" })).toHaveAttribute("href", "/account/keys")
    view.unmount()
    renderNav([])
    expect(screen.queryByRole("link", { name: "Provider keys" })).toBeNull()
  })

  it("shows all seven links in order with exact hrefs for the system administrator", () => {
    renderNav([...SYSTEM_ADMIN_PERMISSIONS, "vault.manage"])

    const links = navLinks()
    expect(links).toHaveLength(ADMIN_LABELS.length)
    expect(ariaLabels(links)).toEqual(ADMIN_LABELS)
    expect(links.map((link) => link.getAttribute("href"))).toEqual(ADMIN_HREFS)
    expect(links[0]?.getAttribute("title")).toBeNull()
  })

  it("shows three links without Accounts with system.settings.read only", () => {
    renderNav(SETTINGS_READER_PERMISSIONS)

    const links = navLinks()
    expect(links).toHaveLength(3)
    expect(ariaLabels(links)).toEqual([
      "Account",
      "Provider catalog",
      "Quotas",
    ])
    expect(
      screen.queryByRole("link", { name: "Accounts" })
    ).not.toBeInTheDocument()
  })

  it("shows only Account without system permissions", () => {
    renderNav([])

    const links = navLinks()
    expect(links).toHaveLength(1)
    expect(ariaLabels(links)).toEqual(["Account"])
    expect(screen.queryByText("Administration")).not.toBeInTheDocument()
    expect(screen.queryByRole("link", { name: "Playground" })).not.toBeInTheDocument()
    expect(screen.queryByRole("link", { name: "Activity" })).not.toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: "Routing" })
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole("link", { name: "Providers" })
    ).not.toBeInTheDocument()
  })

  it("hides every gated link while the system access is unknown", () => {
    renderNav(undefined)

    expect(ariaLabels(navLinks())).toEqual(["Account"])
  })

  it("shows Models, Storage and Updates, but no Cache or Accounts link, with system.settings.write alone", () => {
    renderNav(["system.settings.write"])

    expect(ariaLabels(navLinks())).toEqual(["Account", "Models", "Storage", "Updates"])
    expect(screen.getByRole("link", { name: "Models" })).toHaveAttribute("href", "/system/models")
    expect(screen.getByRole("link", { name: "Storage" })).toHaveAttribute("href", "/system/storage")
    expect(screen.queryByRole("link", { name: "Cache" })).not.toBeInTheDocument()
  })

  it("hides Models and Storage from a settings reader without system.settings.write", () => {
    renderNav(SETTINGS_READER_PERMISSIONS)

    expect(screen.queryByRole("link", { name: "Models" })).not.toBeInTheDocument()
    expect(screen.queryByRole("link", { name: "Storage" })).not.toBeInTheDocument()
  })

  it("shows Provider catalog (hosting the Credentials tab) with system.credentials.manage alone", () => {
    renderNav(["system.credentials.manage"])
    expect(ariaLabels(navLinks())).toEqual(["Account", "Provider catalog"])
    expect(screen.getByRole("link", { name: "Provider catalog" })).toHaveAttribute("href", "/system/providers")
  })

  it("does not show Capacity with allocation management alone", () => {
    renderNav(["system.allocations.manage"])
    expect(ariaLabels(navLinks())).toEqual(["Account"])
  })

  it("does not show the Accounts link to a system administrator", () => {
    renderNav(SYSTEM_ADMIN_PERMISSIONS)

    expect(
      screen.queryByRole("link", { name: "Accounts" })
    ).not.toBeInTheDocument()
  })
})

describe("NavList collapsed mode", () => {
  it("keeps every aria-label and title without visible text", () => {
    renderNav([...SYSTEM_ADMIN_PERMISSIONS, "vault.manage"], true)

    const links = navLinks()
    expect(links).toHaveLength(ADMIN_LABELS.length)
    for (const label of ADMIN_LABELS) {
      const link = screen.getByRole("link", { name: label })
      expect(link.getAttribute("aria-label")).toBe(label)
      expect(link.getAttribute("title")).toBe(label)
      expect(link.textContent).toBe("")
    }
    expect(ariaLabels(links)).toEqual(ADMIN_LABELS)
  })
})
