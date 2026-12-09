import type { EmbeddedBuildInfo, ReleaseChannel } from "./types"

declare const __POLYWEB_BUILD__: EmbeddedBuildInfo | undefined

const DEFAULT_DOCS_ORIGIN = "https://docs.polyweb.dev"

const FALLBACK_BUILD: EmbeddedBuildInfo = {
  version: "0.1.0",
  git_sha: "dev",
  channel: "dev",
  built_at: "dev",
}

/** Return the build identity baked into this dashboard bundle at compile time. */
export function getEmbeddedBuildInfo(): EmbeddedBuildInfo {
  if (typeof __POLYWEB_BUILD__ === "undefined") return FALLBACK_BUILD
  return __POLYWEB_BUILD__
}

/** Convert a SemVer string into its permanent `/releases/<slug>/` path segment. */
export function releaseSlug(version: string): string {
  const cleaned = version.replace(/^v/i, "")
  return `v${cleaned.replace(/[^0-9A-Za-z]+/g, "-").replace(/^-|-$/g, "").toLowerCase()}`
}

export interface HelpLinkOptions {
  readonly docsOrigin?: string
}

/**
 * Resolve the Help link for one dashboard build identity.
 *
 * Supported builds open their matching guide set (`/beta/`, `/nightly/`, or
 * `/versions/vX.Y/`).
 */
export function resolveHelpUrl(
  build: Pick<EmbeddedBuildInfo, "version" | "channel">,
  options: HelpLinkOptions = {}
): string {
  const origin = (options.docsOrigin ?? DEFAULT_DOCS_ORIGIN).replace(/\/+$/, "")
  return channelGuideUrl(build.version, build.channel, origin)
}

function channelGuideUrl(version: string, channel: ReleaseChannel, origin: string): string {
  if (channel === "nightly") return `${origin}/nightly/`
  if (channel === "beta") return `${origin}/beta/`
  if (channel === "stable") {
    const match = /^v?(\d+)\.(\d+)\./.exec(version)
    if (match) return `${origin}/versions/v${match[1]}.${match[2]}/`
  }
  return `${origin}/`
}
