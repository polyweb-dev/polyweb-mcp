import { useEffect, useMemo, useState } from "react"
import type { FormEvent } from "react"
import { providersForOperation } from "@/domains/providers"
import type { ProjectProvider, ProviderIdentity } from "@/domains/providers"
import type { FetchResponse, SearchResponse, SearchResult } from "@/domains/execution"
import { useProjectExecution } from "@/domains/execution/state/useProjectExecution"
import type { CacheMode } from "@/shared/lib/cacheProvenance"
import { useAppDispatch, useAppSelector } from "@/store/hooks"
import {
  selectActiveFetch,
  selectActiveSearch,
  selectCacheMode,
  selectFetchError,
  selectFetchUrl,
  selectHasFetchContent,
  selectHasSearchContent,
  selectIsFetching,
  selectIsSearching,
  selectMode,
  selectQuery,
  selectResultCount,
  selectSearchError,
  selectSelectedProviderId,
  setCacheMode as setCacheModeAction,
  setFetchUrl as setFetchUrlAction,
  setMode as setModeAction,
  setQuery as setQueryAction,
  setResultCount as setResultCountAction,
  setSelectedProviderId as setSelectedProviderIdAction,
} from "@/store/playgroundSlice"
import type { PlaygroundMode } from "@/store/playgroundSlice"
import { useResultPreview } from "./useResultPreview"
import { createExecuteHandler } from "./playgroundExecuteAction"
import { createFetchResultHandler } from "./playgroundFetchAction"
import {
  alignDraftMode,
  computeScrapeCreatorsCost,
  createScrapeCreatorsDraft,
  createScrapeCreatorsDraftActions,
  DEFAULT_SCRAPECREATORS_POLICY,
  setDraftOperation,
  syncDraftWithFetchUrl,
  type ScrapeCreatorsCostSummary,
  type ScrapeCreatorsDraft,
  type ScrapeCreatorsFilterValue,
  type ScrapeCreatorsPolicy,
} from "./scrapecreatorsDraft"

export type { PlaygroundMode }

/**
 * Project inputs of the playground: the project provider view and the
 * execution permissions of the caller in the URL project.
 */
export interface PlaygroundScope {
  /** URL project id, used to build the provider setup link. */
  projectId: string
  /** Project provider view; empty without `providers.read`. */
  providers: readonly ProjectProvider[]
  orderedProviders?: Record<PlaygroundMode, ProjectProvider[]>
  systemDisabledProviders?: Record<PlaygroundMode, ProviderIdentity[]>
  providersLoading: boolean
  /** The provider view read settled successfully at least once. */
  providersReady: boolean
  /** The provider view read failed; a retry is offered. */
  providersError: boolean
  retryProviders: () => void
  canSearch: boolean
  canFetch: boolean
  canManageSettings?: boolean
  canEditSystem?: boolean
  scrapecreatorsPolicy?: ScrapeCreatorsPolicy
}

export interface PlaygroundController {
  mode: PlaygroundMode
  query: string
  fetchUrl: string
  selectedProviderId: string
  resultCount: number
  cacheMode: CacheMode
  projectId: string
  eligibleProviders: ProjectProvider[]
  /** Pooled providers hidden from the active picker because they are disabled in Provider catalog. */
  systemDisabledProviders: readonly ProviderIdentity[]
  /** Ready view with no provider that can run the active mode. */
  noProviderForMode: boolean
  providersError: boolean
  retryProviders: () => void
  canSearch: boolean
  canFetch: boolean
  canManageSettings: boolean
  canEditSystem: boolean
  hasSearchContent: boolean
  hasFetchContent: boolean
  activeSearch: SearchResponse | null
  activeFetch: FetchResponse | null
  isSearching: boolean
  isFetching: boolean
  searchError: string | null
  fetchError: string | null
  selectedResultForPreview: SearchResult | null
  copied: boolean
  scDraft: ScrapeCreatorsDraft
  scPolicy: ScrapeCreatorsPolicy
  scCost: ScrapeCreatorsCostSummary
  scSubmitBlocked: boolean
  setQuery: (value: string) => void
  setFetchUrl: (value: string) => void
  setSelectedProviderId: (value: string) => void
  setResultCount: (value: number) => void
  setCacheMode: (value: CacheMode) => void
  setSelectedResultForPreview: (value: SearchResult | null) => void
  setScPlatform: (platform: string) => void
  setScResource: (resource: string) => void
  setScFilter: (key: string, value: ScrapeCreatorsFilterValue | null) => void
  setScCursor: (cursor: string) => void
  setScPage: (page: string) => void
  setScCacheMaxAge: (value: string) => void
  setScRoutingMode: (mode: "require" | "prefer") => void
  setScAllowFallback: (allow: boolean) => void
  setScPaidOptInConfirmed: (confirmed: boolean) => void
  copyToClipboard: (text: string) => void
  handleExecute: (e?: FormEvent) => Promise<void>
  handleLoadNextPage: (cursor: string) => Promise<void>
  switchMode: (next: PlaygroundMode) => void
  handleFetchResult: (result: SearchResult) => Promise<void>
}

/** A mode the caller lacks permission for falls back to the permitted one. */
function resolveMode(mode: PlaygroundMode, scope: PlaygroundScope): PlaygroundMode {
  if (mode === "search" && !scope.canSearch && scope.canFetch) return "fetch"
  if (mode === "fetch" && !scope.canFetch && scope.canSearch) return "search"
  return mode
}

/**
 * `auto`/`all` always pass through; a pinned id that is no longer eligible for
 * the active mode falls back to `auto` for display and for the next request.
 */
function resolveEffectiveProviderId(
  selectedProviderId: string,
  eligibleProviders: readonly ProjectProvider[]
): string {
  if (selectedProviderId === "auto" || selectedProviderId === "all") return selectedProviderId
  return eligibleProviders.some((provider) => provider.id === selectedProviderId)
    ? selectedProviderId
    : "auto"
}

/** Slice-backed controller fields, selected in one place to stay within budget. */
function usePlaygroundSliceFields() {
  return {
    mode: useAppSelector(selectMode),
    query: useAppSelector(selectQuery),
    fetchUrl: useAppSelector(selectFetchUrl),
    selectedProviderId: useAppSelector(selectSelectedProviderId),
    resultCount: useAppSelector(selectResultCount),
    cacheMode: useAppSelector(selectCacheMode),
    activeSearch: useAppSelector(selectActiveSearch),
    activeFetch: useAppSelector(selectActiveFetch),
    isSearching: useAppSelector(selectIsSearching),
    isFetching: useAppSelector(selectIsFetching),
    searchError: useAppSelector(selectSearchError),
    fetchError: useAppSelector(selectFetchError),
    hasSearchContent: useAppSelector(selectHasSearchContent),
    hasFetchContent: useAppSelector(selectHasFetchContent),
  }
}

/** Transient ScrapeCreators draft state kept local per Playground session. */
function useScrapeCreatorsDraftState(
  mode: PlaygroundMode,
  fetchUrl: string,
  selectedProviderId: string,
  policy: ScrapeCreatorsPolicy,
) {
  const [rawDraft, setRawDraft] = useState<ScrapeCreatorsDraft>(() =>
    createScrapeCreatorsDraft(mode, fetchUrl),
  )
  const scDraft = alignDraftMode(rawDraft, mode, fetchUrl)
  const scCost = useMemo(() => computeScrapeCreatorsCost(scDraft, policy), [scDraft, policy])
  const scSubmitBlocked =
    selectedProviderId === "scrapecreators" && scCost.requiresPaidOptIn && !scDraft.paidOptInConfirmed
  const actions = createScrapeCreatorsDraftActions(setRawDraft, mode, fetchUrl)
  return { scDraft, scCost, scSubmitBlocked, setRawDraft, ...actions }
}

function shouldResetProviderForMode(
  next: PlaygroundMode,
  selectedProviderId: string,
  providers: readonly ProjectProvider[],
): boolean {
  if (next === "fetch" && selectedProviderId === "all") return true
  if (selectedProviderId === "auto" || selectedProviderId === "all") return false
  return !providersForOperation(providers, next).some((provider) => provider.id === selectedProviderId)
}

function activeContinuationContext(fields: {
  mode: PlaygroundMode
  activeSearch: SearchResponse | null
  activeFetch: FetchResponse | null
}) {
  if (fields.mode === "search") {
    const meta = fields.activeSearch?.providerMetadata
    return {
      providerId: fields.activeSearch?.selectedProviderId,
      platform: meta?.platform,
      resource: meta?.resource,
    }
  }
  const meta = fields.activeFetch?.providerMetadata
  return {
    providerId: fields.activeFetch?.providerId,
    platform: meta?.platform,
    resource: meta?.resource,
  }
}

/**
 * Interaction coordination for the project search/fetch playground. Composer
 * drafts, view mode, request options, latest results, and execution status are
 * Redux state of the project store (persisted); only inspector/clipboard and
 * transient ScrapeCreators option drafts stay local.
 */
export function usePlaygroundController(scope: PlaygroundScope): PlaygroundController {
  const { providers, providersLoading } = scope
  const { runSearch, runFetch } = useProjectExecution()
  const dispatch = useAppDispatch()
  const sliceFields = usePlaygroundSliceFields()
  const fields = { ...sliceFields, mode: resolveMode(sliceFields.mode, scope) }
  const preview = useResultPreview()
  const scPolicy = scope.scrapecreatorsPolicy ?? DEFAULT_SCRAPECREATORS_POLICY
  const eligibleProviders = scope.orderedProviders?.[fields.mode] ?? providersForOperation(providers, fields.mode)
  const selectedProviderId = resolveEffectiveProviderId(fields.selectedProviderId, eligibleProviders)

  useEffect(() => {
    if (!providersLoading && selectedProviderId !== fields.selectedProviderId) {
      dispatch(setSelectedProviderIdAction("auto"))
    }
  }, [dispatch, fields.selectedProviderId, providersLoading, selectedProviderId])

  const sc = useScrapeCreatorsDraftState(fields.mode, fields.fetchUrl, selectedProviderId, scPolicy)
  const setSelectedProviderId = (value: string) => {
    dispatch(setSelectedProviderIdAction(value))
    sc.setRawDraft((prev) => ({ ...prev, paidOptInConfirmed: false }))
  }
  const setFetchUrl = (value: string) => {
    dispatch(setFetchUrlAction(value))
    if (fields.mode === "fetch") {
      sc.setRawDraft((prev) => syncDraftWithFetchUrl(prev.mode === "fetch" ? prev : createScrapeCreatorsDraft("fetch", value), value))
    }
  }
  const execute = createExecuteHandler({
    mode: fields.mode, query: fields.query, fetchUrl: fields.fetchUrl, selectedProviderId,
    resultCount: fields.resultCount, cacheMode: fields.cacheMode, eligibleProviders,
    scrapecreators: { draft: sc.scDraft, cost: sc.scCost, submitBlocked: sc.scSubmitBlocked },
    continuation: activeContinuationContext(fields),
    runSearch, runFetch, showResult: preview.setSelectedResultForPreview,
  })
  const switchMode = (next: PlaygroundMode) => {
    if (next === "search" ? !scope.canSearch : !scope.canFetch) return
    if (shouldResetProviderForMode(next, selectedProviderId, providers)) setSelectedProviderId("auto")
    sc.setRawDraft((prev) => setDraftOperation(prev, next, fields.fetchUrl))
    dispatch(setModeAction(next))
    preview.setSelectedResultForPreview(null)
  }
  const fetchResult = createFetchResultHandler({
    selectedProviderId, cacheMode: fields.cacheMode, providers, isSearching: fields.isSearching,
    isFetching: fields.isFetching, runFetch, setSelectedProviderId, setFetchUrl, switchMode,
    isEligibleForFetch: (provider) => provider.effectiveOperations.includes("fetch"),
  })

  return {
    ...fields,
    projectId: scope.projectId, eligibleProviders, selectedProviderId,
    systemDisabledProviders: scope.systemDisabledProviders?.[fields.mode] ?? [],
    noProviderForMode: scope.providersReady && eligibleProviders.length === 0,
    providersError: scope.providersError, retryProviders: scope.retryProviders,
    canSearch: scope.canSearch, canFetch: scope.canFetch,
    canManageSettings: scope.canManageSettings ?? false,
    canEditSystem: scope.canEditSystem ?? false,
    selectedResultForPreview: preview.selectedResultForPreview, copied: preview.copied,
    scDraft: sc.scDraft, scPolicy, scCost: sc.scCost, scSubmitBlocked: sc.scSubmitBlocked,
    setQuery: (value) => dispatch(setQueryAction(value)),
    setFetchUrl, setSelectedProviderId,
    setResultCount: (value) => dispatch(setResultCountAction(value)),
    setCacheMode: (value) => dispatch(setCacheModeAction(value)),
    setSelectedResultForPreview: preview.setSelectedResultForPreview,
    setScPlatform: sc.setScPlatform, setScResource: sc.setScResource, setScFilter: sc.setScFilter,
    setScCursor: sc.setScCursor, setScPage: sc.setScPage, setScCacheMaxAge: sc.setScCacheMaxAge,
    setScRoutingMode: sc.setScRoutingMode, setScAllowFallback: sc.setScAllowFallback,
    setScPaidOptInConfirmed: sc.setScPaidOptInConfirmed, copyToClipboard: preview.copyToClipboard,
    handleExecute: (e) => execute(e),
    handleLoadNextPage: async (cursor) => { sc.setScCursor(cursor); await execute(undefined, cursor) },
    switchMode,
    handleFetchResult: async (result) => { if (scope.canFetch) await fetchResult(result) },
  }
}
