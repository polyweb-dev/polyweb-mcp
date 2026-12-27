import { describe, expect, it, vi } from "vitest"
import type { ProjectSettings } from "@/domains/settings"
import { mapSearchResponse } from "@/services/api/mappers"
import { createExecuteHandler } from "./playgroundExecuteAction"
import { FETCH_PLATFORMS, SEARCH_PLATFORMS } from "./scrapecreatorsCatalog"
import {
  alignDraftMode,
  buildScrapeCreatorsProviderOptions,
  computeScrapeCreatorsCost,
  createScrapeCreatorsDraft,
  createScrapeCreatorsDraftActions,
  policyFromProjectSettings,
  setDraftCacheMaxAge,
  setDraftCursor,
  setDraftFilter,
  setDraftOperation,
  setDraftPage,
  setDraftPlatform,
  setDraftResource,
  syncDraftWithFetchUrl,
} from "./scrapecreatorsDraft"

describe("scrapecreatorsDraft", () => {
  it("exposes all 15 search platforms and 30 fetch platforms from the backend descriptor catalog", () => {
    expect(SEARCH_PLATFORMS).toHaveLength(15)
    expect(FETCH_PLATFORMS).toHaveLength(30)
  })

  it("clears incompatible options, cursor, page, and paid opt-in when changing platform, resource, or operation", () => {
    let draft = createScrapeCreatorsDraft("search")
    expect(draft.platform).toBe("google")
    expect(draft.resource).toBe("search")

    draft = setDraftResource(draft, "company_ads")
    draft = setDraftFilter(draft, "domain", "example.com")
    draft = setDraftFilter(draft, "get_ad_details", true)
    draft = setDraftCursor(draft, "cur-page-2")
    draft = { ...draft, paidOptInConfirmed: true }

    expect(computeScrapeCreatorsCost(draft).maxCredits).toBe(25)
    expect(computeScrapeCreatorsCost(draft).requiresPaidOptIn).toBe(true)
    expect(buildScrapeCreatorsProviderOptions(draft)).toEqual({
      platform: "google",
      resource: "company_ads",
      domain: "example.com",
      get_ad_details: true,
      cursor: "cur-page-2",
    })

    // Switching resource clears incompatible filters (domain, get_ad_details), cursor, and paid opt-in.
    const switchedResource = setDraftResource(draft, "search")
    expect(switchedResource.filters).toEqual({})
    expect(switchedResource.cursor).toBe("")
    expect(switchedResource.paidOptInConfirmed).toBe(false)
    expect(computeScrapeCreatorsCost(switchedResource).maxCredits).toBe(1)

    // Switching platform clears incompatible filters & resets to new platform default resource.
    const switchedPlatform = setDraftPlatform(draft, "tiktok")
    expect(switchedPlatform.platform).toBe("tiktok")
    expect(switchedPlatform.resource).toBe("keyword")
    expect(switchedPlatform.filters).toEqual({})
    expect(switchedPlatform.cursor).toBe("")
    expect(switchedPlatform.paidOptInConfirmed).toBe(false)

    // Switching operation (Search -> Fetch) clears search state and infers platform from fetch URL.
    const switchedOp = setDraftOperation(draft, "fetch", "https://www.instagram.com/p/abc123/")
    expect(switchedOp.mode).toBe("fetch")
    expect(switchedOp.platform).toBe("instagram")
    expect(switchedOp.filters).toEqual({})
    expect(switchedOp.cursor).toBe("")
    expect(switchedOp.paidOptInConfirmed).toBe(false)
  })

  it("infers fetch platform from pasted URL and clears cache_max_age when route is uncacheable", () => {
    let draft = createScrapeCreatorsDraft("fetch", "https://www.instagram.com/p/xyz/")
    expect(draft.platform).toBe("instagram")
    expect(draft.resource).toBe("post")
    draft = setDraftCacheMaxAge(draft, "7d")
    expect(buildScrapeCreatorsProviderOptions(draft)).toMatchObject({
      platform: "instagram",
      resource: "post",
      cache_max_age: "7d",
    })

    // Switching to comments clears cache_max_age (comments is not cacheable) and supports 15cr multiplier.
    draft = setDraftResource(draft, "comments")
    expect(draft.cacheMaxAge).toBe("")
    draft = setDraftFilter(draft, "include_replies", true)
    expect(computeScrapeCreatorsCost(draft).maxCredits).toBe(15)

    // Pasting a TikTok URL auto-switches platform and drops Instagram filters.
    const synced = syncDraftWithFetchUrl(draft, "https://www.tiktok.com/@creator/video/123")
    expect(synced.platform).toBe("tiktok")
    expect(synced.resource).toBe("video")
    expect(synced.filters).toEqual({})
    expect(synced.paidOptInConfirmed).toBe(false)
  })

  it("auto-infers canonical Fetch resource from pasted URLs unless the user manually picked one", () => {
    let draft = createScrapeCreatorsDraft("fetch")
    expect(draft.platform).toBe("instagram")
    expect(draft.resource).toBe("post")

    // Same platform (instagram): profile URL updates resource from default post -> profile
    draft = syncDraftWithFetchUrl(draft, "https://www.instagram.com/instagram/")
    expect(draft.platform).toBe("instagram")
    expect(draft.resource).toBe("profile")

    // Switching back to a post URL updates resource back to post
    draft = syncDraftWithFetchUrl(draft, "https://www.instagram.com/p/ABC123/")
    expect(draft.resource).toBe("post")

    // Cross-platform URLs infer both platform and canonical resource
    expect(syncDraftWithFetchUrl(draft, "https://www.youtube.com/@mkbhd")).toMatchObject({ platform: "youtube", resource: "channel" })
    expect(syncDraftWithFetchUrl(draft, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")).toMatchObject({ platform: "youtube", resource: "video" })
    expect(syncDraftWithFetchUrl(draft, "https://x.com/openai")).toMatchObject({ platform: "twitter", resource: "profile" })
    expect(syncDraftWithFetchUrl(draft, "https://www.reddit.com/r/python/")).toMatchObject({ platform: "reddit", resource: "subreddit" })
    expect(syncDraftWithFetchUrl(draft, "https://www.amazon.com/shop/creator")).toMatchObject({ platform: "amazon", resource: "shop" })

    // Explicit user choice on same platform is respected when pasting another URL
    const manual = setDraftResource(draft, "comments")
    expect(syncDraftWithFetchUrl(manual, "https://www.instagram.com/instagram/").resource).toBe("comments")
  })

  it("computes 26cr base cost, paid AI transcript opt-in, transcript timeout, and blocks allow_long_transcription", () => {
    let draft = createScrapeCreatorsDraft("fetch")
    draft = setDraftPlatform(draft, "tiktok")
    draft = setDraftResource(draft, "audience")
    const audienceCost = computeScrapeCreatorsCost(draft)
    expect(audienceCost.maxCredits).toBe(26)
    expect(audienceCost.isMultiCredit).toBe(true)
    expect(audienceCost.requiresPaidOptIn).toBe(true)

    let tx = setDraftPlatform(createScrapeCreatorsDraft("fetch"), "instagram")
    tx = setDraftResource(tx, "transcript")
    tx = setDraftFilter(tx, "allow_long_transcription", true)
    const txCost = computeScrapeCreatorsCost(tx)
    expect(txCost.isPaidTranscript).toBe(true)
    expect(txCost.requiresPaidOptIn).toBe(true)
    expect(txCost.hasLongTranscriptNotice).toBe(true)
    expect(txCost.timeoutMs).toBe(100_000)
    expect(buildScrapeCreatorsProviderOptions(tx)).not.toHaveProperty("allow_long_transcription")

    // Dedicated Facebook transcript routes (short_free_long_paid without get_transcript toggle) require paid opt-in.
    for (const resource of ["transcript", "ad_transcript"]) {
      const fbTx = setDraftResource(setDraftPlatform(createScrapeCreatorsDraft("fetch"), "facebook"), resource)
      const fbCost = computeScrapeCreatorsCost(fbTx)
      expect(fbCost.isPaidTranscript).toBe(true)
      expect(fbCost.requiresPaidOptIn).toBe(true)
    }
  })

  it("reads project policy guardrails and toggles cursor/page mutually exclusively", () => {
    const settings: ProjectSettings = {
      systemRevision: 1,
      projectRevision: 1,
      fields: [
        {
          id: "execution.scrapecreators_max_credits_per_call",
          section: "execution",
          attribute: "scrapecreators_max_credits_per_call",
          effectiveValue: 5,
          provenance: "project_override",
          systemDefault: 1,
          projectOverride: 5,
          overrideAllowed: true,
          systemLimit: 100,
          constraintApplied: false,
        },
        {
          id: "execution.scrapecreators_multi_credit_enabled",
          section: "execution",
          attribute: "scrapecreators_multi_credit_enabled",
          effectiveValue: false,
          provenance: "system_default",
          systemDefault: false,
          projectOverride: null,
          overrideAllowed: true,
          systemLimit: null,
          constraintApplied: false,
        },
      ],
    }
    const policy = policyFromProjectSettings(settings)
    expect(policy.maxCreditsPerCall).toBe(5)
    expect(policy.multiCreditEnabled).toBe(false)

    let draft = setDraftResource(createScrapeCreatorsDraft("search"), "company_ads")
    draft = setDraftFilter(draft, "get_ad_details", true)
    const cost = computeScrapeCreatorsCost(draft, policy)
    expect(cost.policyWarnings.length).toBeGreaterThanOrEqual(2)

    let google = createScrapeCreatorsDraft("search")
    google = setDraftPage(google, "2")
    expect(google.page).toBe("2")
    google = setDraftCursor(google, "next-token")
    expect(google.cursor).toBe("next-token")
    expect(google.page).toBe("")

    // Bound actions align mode and apply all transient draft setters cleanly.
    let current = createScrapeCreatorsDraft("search")
    const actions = createScrapeCreatorsDraftActions(
      (fn) => { current = fn(current) },
      "fetch",
      "https://www.instagram.com/p/demo/",
    )
    expect(alignDraftMode(current, "fetch", "https://www.instagram.com/p/demo/").mode).toBe("fetch")
    actions.setScPlatform("instagram")
    actions.setScResource("post")
    actions.setScFilter("download_media", true)
    actions.setScCacheMaxAge("7d")
    actions.setScCursor("cur-a")
    actions.setScPage("2")
    actions.setScRoutingMode("prefer")
    actions.setScAllowFallback(true)
    actions.setScPaidOptInConfirmed(true)
    expect(current).toMatchObject({
      mode: "fetch",
      platform: "instagram",
      resource: "post",
      cacheMaxAge: "7d",
      page: "2",
      routingMode: "prefer",
      allowFallback: true,
      paidOptInConfirmed: true,
    })

    // Continuation under Provider: Auto pins ScrapeCreators + route + cursor without dropping cursor.
    const runSearch = vi.fn().mockResolvedValue(null)
    const runFetch = vi.fn().mockResolvedValue(null)
    const exec = createExecuteHandler({
      mode: "search",
      query: "demo",
      fetchUrl: "",
      selectedProviderId: "auto",
      resultCount: 5,
      eligibleProviders: [{ id: "scrapecreators" }],
      scrapecreators: {
        draft: createScrapeCreatorsDraft("search"),
        cost: computeScrapeCreatorsCost(createScrapeCreatorsDraft("search")),
        submitBlocked: false,
      },
      continuation: { providerId: "scrapecreators", platform: "tiktok", resource: "keyword" },
      runSearch,
      runFetch,
      showResult: vi.fn(),
    })
    void exec(undefined, "cur-page-2")
    expect(runSearch).toHaveBeenCalledWith(
      expect.objectContaining({
        providerIds: ["scrapecreators"],
        providerOptions: {
          scrapecreators: { platform: "tiktok", resource: "keyword", cursor: "cur-page-2" },
        },
      }),
    )

    // Cross-provider fallback does not miscount as a retry; same-provider retry counts 1.
    const fallbackMapped = mapSearchResponse(
      {
        query: "demo",
        results: [],
        total_results: 0,
        provider: "tavily",
        usage: null,
        waterfall: [
          { provider: "exa", status: "failed", latency_ms: 40, results_count: 0 },
          { provider: "tavily", status: "success", latency_ms: 80, results_count: 1 },
        ],
      },
      { wallClockMs: 120, catalogNameOf: (id) => id },
    )
    expect(fallbackMapped.retryCount).toBeUndefined()
    const retryMapped = mapSearchResponse(
      {
        query: "demo",
        results: [],
        total_results: 0,
        provider: "scrapecreators",
        usage: null,
        waterfall: [
          { provider: "scrapecreators", status: "failed", latency_ms: 40, results_count: 0 },
          { provider: "scrapecreators", status: "success", latency_ms: 80, results_count: 1 },
        ],
      },
      { wallClockMs: 120, catalogNameOf: (id) => id },
    )
    expect(retryMapped.retryCount).toBe(1)
  })
})
