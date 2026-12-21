import { describe, expect, it } from "vitest"
import {
  formatBypassReason,
  formatCacheAge,
  formatCacheDuration,
  formatCacheOnlyMiss,
  formatCacheSavingsUsd,
  formatCacheTierLabel,
  formatSimilarityPercent,
  formatVolatilityLabel,
  isCacheHitTier,
  parseCacheOnlyMissMessage,
} from "./cacheProvenance"

describe("cacheProvenance formatters", () => {
  it("formats tiers, volatility labels, compact durations, savings, similarity, and bypass reasons cleanly", () => {
    expect(formatCacheTierLabel("exact")).toBe("Exact match")
    expect(formatCacheTierLabel("semantic")).toBe("Semantic")
    expect(formatCacheTierLabel("hybrid")).toBe("Hybrid")
    expect(formatCacheTierLabel("url")).toBe("URL")
    expect(formatCacheTierLabel("miss")).toBe("Live")
    expect(formatCacheTierLabel("bypass")).toBe("Bypass")
    expect(formatCacheTierLabel("bypass", "cache_mode_live")).toBe("Live")
    expect(formatCacheTierLabel("bypass", "pii:ssn")).toBe("Bypass")
    expect(isCacheHitTier("hybrid")).toBe(true)
    expect(isCacheHitTier("miss")).toBe(false)
    expect(isCacheHitTier("bypass")).toBe(false)

    expect(formatVolatilityLabel("realtime")).toBe("Realtime")
    expect(formatVolatilityLabel("dynamic")).toBe("Dynamic")
    expect(formatVolatilityLabel("semi_static")).toBe("Semi-static")
    expect(formatVolatilityLabel("evergreen")).toBe("Evergreen")

    expect(formatCacheDuration(0.4)).toBe("< 1s")
    expect(formatCacheDuration(12)).toBe("12s")
    expect(formatCacheDuration(240)).toBe("4m")
    expect(formatCacheDuration(7200)).toBe("2h")
    expect(formatCacheDuration(259200)).toBe("3d")
    expect(formatCacheAge(null, null)).toBe("—")
    expect(formatCacheAge(-5, new Date(Date.now() - 125_000).toISOString())).toBe("2m")
    expect(formatCacheAge(-5, null)).toBe("—")

    expect(formatSimilarityPercent(0.95)).toBe("95%")
    expect(formatSimilarityPercent(Number.NaN)).toBeUndefined()
    expect(formatSimilarityPercent(-0.1)).toBeUndefined()
    expect(formatSimilarityPercent(1.2)).toBeUndefined()

    expect(formatCacheSavingsUsd(0.005)).toBe("$0.0050")
    expect(formatCacheSavingsUsd(0.25)).toBe("$0.25")
    expect(formatCacheSavingsUsd(0)).toBe("$0.00")

    expect(formatBypassReason("cache_mode_live")).toBe("Bypassed by Live cache mode")
    expect(formatBypassReason("compliance:zdr")).toBe("Zero data retention")
    expect(formatBypassReason("compliance:hipaa")).toBe("HIPAA compliance")
    expect(formatBypassReason("ttl_zero")).toBe("TTL is set to 0")
    expect(formatBypassReason("cache_unavailable")).toBe("Cache store unavailable")
    expect(formatBypassReason("cache_disabled")).toBe("Caching is disabled for this project")
    expect(formatBypassReason("sensitive:private_host")).toBe("Sensitive content")
    expect(formatBypassReason("pii:ssn")).toBe("Personal data detected")
    expect(formatBypassReason("caller:no_cache")).toBe("Caller requested no cache")
    expect(formatBypassReason("caller:max_age_zero")).toBe("Caller requested max-age 0")
    expect(formatBypassReason("stateful_fetch")).toBe("Stateful fetch options")

    expect(formatCacheOnlyMiss(504, { code: "cache_only_miss", bypass_reason: "cache_miss" })).toBe(
      "Not in cache. Switch cache mode to Auto or Live to fetch upstream"
    )
    expect(formatCacheOnlyMiss(504, { code: "cache_only_miss", bypass_reason: "compliance:zdr" })).toBe(
      "Cache bypassed. Zero data retention. Switch cache mode to Live to fetch upstream"
    )
    expect(formatCacheOnlyMiss(504, { detail: { code: "cache_only_miss", bypass_reason: "pii:ssn" } })).toBe(
      "Cache bypassed. Personal data detected. Switch cache mode to Live to fetch upstream"
    )
    expect(parseCacheOnlyMissMessage("Not in cache. Switch cache mode to Auto or Live to fetch upstream")).toEqual({
      title: "Not in cache",
      body: "Switch cache mode to Auto or Live to fetch upstream",
    })
    expect(parseCacheOnlyMissMessage("Cache bypassed. Personal data detected. Switch cache mode to Live to fetch upstream")).toEqual({
      title: "Cache bypassed",
      body: "Personal data detected. Switch cache mode to Live to fetch upstream",
    })
    expect(parseCacheOnlyMissMessage("backend went away")).toBeNull()
    expect(formatCacheOnlyMiss(504, "primitive")).toBeNull()
    expect(formatCacheOnlyMiss(500, { code: "cache_only_miss" })).toBeNull()
  })
})
