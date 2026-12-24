import type { SearchResult } from "@/domains/execution"
import type { ProjectProvider } from "@/domains/providers"
import type { ProjectExecutionValue } from "@/domains/execution/state/projectExecutionContext"
import type { CacheMode } from "@/shared/lib/cacheProvenance"
import type { PlaygroundMode } from "@/store/playgroundSlice"
import { cacheModeOverride } from "./playgroundExecuteAction"
import { SCRAPECREATORS_STANDARD_TIMEOUT_MS } from "./scrapecreatorsCatalog"

export interface FetchResultDeps {
  selectedProviderId: string
  cacheMode?: CacheMode
  providers: readonly ProjectProvider[]
  isSearching: boolean
  isFetching: boolean
  runFetch: ProjectExecutionValue["runFetch"]
  setSelectedProviderId: (value: string) => void
  setFetchUrl: (value: string) => void
  switchMode: (next: PlaygroundMode) => void
  isEligibleForFetch: (provider: ProjectProvider) => boolean
}

/**
 * Per-result fetch: inherits the pinned provider when it can fetch,
 * otherwise resets to auto, then navigates to Fetch and runs immediately.
 */
export function createFetchResultHandler(
  deps: FetchResultDeps
): (result: SearchResult) => Promise<void> {
  return async (result: SearchResult) => {
    const url = result.url.trim()
    if (deps.isSearching || deps.isFetching || !url) return

    const providerId =
      deps.selectedProviderId !== "auto" &&
      deps.providers.some(
        (provider) =>
          provider.id === deps.selectedProviderId &&
          deps.isEligibleForFetch(provider)
      )
        ? deps.selectedProviderId
        : undefined

    if (!providerId) deps.setSelectedProviderId("auto")
    deps.setFetchUrl(url)
    deps.switchMode("fetch")
    await deps.runFetch({
      url,
      ...(providerId !== undefined ? { providerId } : {}),
      format: "markdown",
      timeoutMs: providerId === "scrapecreators" ? SCRAPECREATORS_STANDARD_TIMEOUT_MS : 15000,
      ...cacheModeOverride(deps.cacheMode),
    })
  }
}
