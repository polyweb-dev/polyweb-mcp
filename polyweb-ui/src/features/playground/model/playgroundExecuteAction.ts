import type { FormEvent } from "react"
import type { SearchResponse, SearchResult } from "@/domains/execution"
import type { ProjectExecutionValue } from "@/domains/execution/state/projectExecutionContext"
import type { CacheMode } from "@/shared/lib/cacheProvenance"
import type { PlaygroundMode } from "@/store/playgroundSlice"
import {
  buildScrapeCreatorsProviderOptions,
  type ScrapeCreatorsCostSummary,
  type ScrapeCreatorsDraft,
} from "./scrapecreatorsDraft"

/** The one field the request helpers read from a picker provider. */
type ProviderRef = { id: string }

export interface ScrapeCreatorsExecuteInput {
  draft: ScrapeCreatorsDraft
  cost: ScrapeCreatorsCostSummary
  submitBlocked: boolean
}

export interface ContinuationContext {
  providerId?: string
  platform?: string | null
  resource?: string | null
}

export interface ExecuteActionDeps {
  mode: PlaygroundMode
  query: string
  fetchUrl: string
  selectedProviderId: string
  resultCount: number
  cacheMode?: CacheMode
  eligibleProviders: readonly ProviderRef[]
  scrapecreators?: ScrapeCreatorsExecuteInput
  continuation?: ContinuationContext
  runSearch: ProjectExecutionValue["runSearch"]
  runFetch: ProjectExecutionValue["runFetch"]
  showResult: (result: SearchResult | null) => void
}

export function resolvePinnedProvider(
  selectedProviderId: string,
  eligibleProviders: readonly ProviderRef[]
): string | undefined {
  if (selectedProviderId === "auto" || selectedProviderId === "all") {
    return undefined
  }
  return eligibleProviders.some((p) => p.id === selectedProviderId)
    ? selectedProviderId
    : undefined
}

export function resolveSearchProviderIds(
  selectedProvider: string | undefined,
  isFanout: boolean,
  eligibleProviders: readonly ProviderRef[]
): string[] | undefined {
  if (selectedProvider !== undefined) return [selectedProvider]
  if (isFanout) return eligibleProviders.map((p) => p.id)
  return undefined
}

export const cacheModeOverride = (cacheMode?: CacheMode): { cacheMode?: CacheMode } =>
  cacheMode !== undefined && cacheMode !== "auto" ? { cacheMode } : {}

function continuationDraft(
  base: ScrapeCreatorsDraft,
  cursorOverride: string,
  continuation?: ContinuationContext,
): ScrapeCreatorsDraft {
  const platform = continuation?.platform || base.platform
  const resource = continuation?.resource || base.resource
  const routeChanged = platform !== base.platform || resource !== base.resource
  return {
    ...base,
    platform,
    resource,
    ...(routeChanged ? { filters: {} } : {}),
    cursor: cursorOverride,
    page: "",
  }
}

function scRequestExtras(
  selectedProvider: string | undefined,
  sc: ScrapeCreatorsExecuteInput | undefined,
  cursorOverride?: string,
  continuation?: ContinuationContext,
) {
  if (selectedProvider !== "scrapecreators" || !sc) return null
  const draft =
    cursorOverride !== undefined ? continuationDraft(sc.draft, cursorOverride, continuation) : sc.draft
  return {
    routingMode: draft.routingMode,
    allowFallback: draft.allowFallback,
    providerOptions: { scrapecreators: buildScrapeCreatorsProviderOptions(draft) },
    timeoutMs: sc.cost.timeoutMs,
  }
}

type ScRequestExtras = NonNullable<ReturnType<typeof scRequestExtras>>

async function runPlaygroundSearch(
  deps: ExecuteActionDeps,
  selectedProvider: string | undefined,
  isFanout: boolean,
  scExtras: ScRequestExtras | null,
): Promise<void> {
  const { resultCount } = deps
  const trimmedQuery = deps.query.trim()
  if (!trimmedQuery) return
  const providerIds = resolveSearchProviderIds(selectedProvider, isFanout, deps.eligibleProviders)
  const scOverrides = scExtras
    ? { routingMode: scExtras.routingMode, allowFallback: scExtras.allowFallback, providerOptions: scExtras.providerOptions }
    : {}
  const res: SearchResponse | null = await deps.runSearch({
    query: trimmedQuery,
    ...(providerIds ? { providerIds } : {}),
    fanout: isFanout,
    maxResults: resultCount,
    timeoutMs: scExtras?.timeoutMs ?? (isFanout ? 15000 : 5000),
    ...scOverrides,
    ...cacheModeOverride(deps.cacheMode),
  })
  deps.showResult(res?.results[0] ?? null)
}

async function runPlaygroundFetch(
  deps: ExecuteActionDeps,
  selectedProvider: string | undefined,
  scExtras: ScRequestExtras | null,
): Promise<void> {
  const trimmedUrl = deps.fetchUrl.trim()
  if (!trimmedUrl) return
  const scOverrides = scExtras
    ? { routingMode: scExtras.routingMode, allowFallback: scExtras.allowFallback, providerOptions: scExtras.providerOptions }
    : {}
  await deps.runFetch({
    url: trimmedUrl,
    ...(selectedProvider !== undefined ? { providerId: selectedProvider } : {}),
    format: "markdown",
    timeoutMs: scExtras?.timeoutMs ?? 15000,
    ...scOverrides,
    ...cacheModeOverride(deps.cacheMode),
  })
  deps.showResult(null)
}

function resolveDispatchProvider(deps: ExecuteActionDeps, isContinuation: boolean): string | undefined {
  const pinned = resolvePinnedProvider(deps.selectedProviderId, deps.eligibleProviders)
  if (pinned !== undefined) return pinned
  if (isContinuation && deps.continuation?.providerId === "scrapecreators") return "scrapecreators"
  return undefined
}

/**
 * Playground submit: pinned providers run as require, otherwise auto. Search
 * previews its first hit; fetch keeps the document view for the new run.
 */
export function createExecuteHandler(
  deps: ExecuteActionDeps,
): (e?: FormEvent, cursorOverride?: string) => Promise<void> {
  return async (e?: FormEvent, cursorOverride?: string) => {
    if (e) e.preventDefault()
    const isContinuation = cursorOverride !== undefined
    const isFanout = !isContinuation && deps.selectedProviderId === "all"
    const selectedProvider = resolveDispatchProvider(deps, isContinuation)
    if (selectedProvider === "scrapecreators" && deps.scrapecreators?.submitBlocked) return
    const scExtras = scRequestExtras(selectedProvider, deps.scrapecreators, cursorOverride, deps.continuation)
    if (deps.mode === "search") {
      await runPlaygroundSearch(deps, selectedProvider, isFanout, scExtras)
    } else {
      await runPlaygroundFetch(deps, selectedProvider, scExtras)
    }
  }
}
