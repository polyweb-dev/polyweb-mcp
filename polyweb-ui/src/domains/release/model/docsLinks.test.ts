import { describe, expect, it } from "vitest"
import { releaseSlug, resolveHelpUrl } from "./docsLinks"

describe("releaseSlug", () => {
  it("normalizes semantic versions into permanent release-note slugs", () => {
    expect(releaseSlug("0.1.0-beta.1")).toBe("v0-1-0-beta-1")
    expect(releaseSlug("v0.3.2")).toBe("v0-3-2")
    expect(releaseSlug("0.2.0-nightly.20261208")).toBe("v0-2-0-nightly-20261208")
  })
})

describe("resolveHelpUrl", () => {
  it("points supported channel builds at their matching guide set", () => {
    expect(resolveHelpUrl({ version: "0.1.0-beta.1", channel: "beta" })).toBe(
      "https://docs.polyweb.dev/beta/"
    )
    expect(resolveHelpUrl({ version: "0.2.0-nightly.20261208", channel: "nightly" })).toBe(
      "https://docs.polyweb.dev/nightly/"
    )
    expect(resolveHelpUrl({ version: "0.3.2", channel: "stable" })).toBe(
      "https://docs.polyweb.dev/versions/v0.3/"
    )
  })
})
