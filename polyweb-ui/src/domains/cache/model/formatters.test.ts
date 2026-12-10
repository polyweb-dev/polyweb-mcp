import { describe, expect, it } from "vitest"
import {
  cacheTierTone,
  categoryLabel,
  categoryTone,
  formatBytes,
  formatCacheAge,
  formatCacheTierLabel,
  formatCacheTierShort,
  formatDurationSeconds,
  formatPercent,
  formatUsdSavings,
  isCacheHitTier,
} from "./formatters"

describe("cache formatters", () => {
  it("identifies hit vs non-hit cache tiers", () => {
    for (const tier of ["exact", "semantic", "bm25", "hybrid", "url", "stale_while_revalidate"]) {
      expect(isCacheHitTier(tier)).toBe(true)
    }
    expect(isCacheHitTier("miss")).toBe(false)
    expect(isCacheHitTier("bypass")).toBe(false)
    expect(isCacheHitTier(null)).toBe(false)
    expect(isCacheHitTier(undefined)).toBe(false)
  })

  it("formats full and short tier labels and tones", () => {
    expect(formatCacheTierLabel("exact")).toBe("L1 exact")
    expect(formatCacheTierLabel("semantic")).toBe("L2 semantic")
    expect(formatCacheTierLabel("bm25")).toBe("BM25")
    expect(formatCacheTierLabel("hybrid")).toBe("Hybrid")
    expect(formatCacheTierLabel("url")).toBe("L3 URL")
    expect(formatCacheTierLabel("stale_while_revalidate")).toBe("Stale cache")
    expect(formatCacheTierLabel("bypass")).toBe("Bypassed")
    expect(formatCacheTierLabel("miss")).toBe("Live")

    expect(formatCacheTierShort("exact")).toBe("L1")
    expect(formatCacheTierShort("semantic")).toBe("L2")
    expect(formatCacheTierShort("bm25")).toBe("BM25")
    expect(formatCacheTierShort("hybrid")).toBe("Hybrid")
    expect(formatCacheTierShort("url")).toBe("URL")
    expect(formatCacheTierShort("stale_while_revalidate")).toBe("SWR")
    expect(formatCacheTierShort("miss")).toBe("Live")

    expect(cacheTierTone("exact")).toBe("success")
    expect(cacheTierTone("url")).toBe("success")
    expect(cacheTierTone("semantic")).toBe("accent")
    expect(cacheTierTone("hybrid")).toBe("accent")
    expect(cacheTierTone("bm25")).toBe("accent")
    expect(cacheTierTone("stale_while_revalidate")).toBe("warning")
    expect(cacheTierTone("miss")).toBe("neutral")
  })

  it("formats cache age across seconds, minutes, hours, days, and timestamps", () => {
    expect(formatCacheAge(2)).toBe("just now")
    expect(formatCacheAge(45)).toBe("45s ago")
    expect(formatCacheAge(180)).toBe("3m ago")
    expect(formatCacheAge(3600)).toBe("1h ago")
    expect(formatCacheAge(5400)).toBe("1h 30m ago")
    expect(formatCacheAge(172800)).toBe("2d ago")
    expect(formatCacheAge(undefined, undefined)).toBe("—")
    expect(formatCacheAge(undefined, "not-a-date")).toBe("—")
    const twoMinutesAgo = new Date(Date.now() - 125_000).toISOString()
    expect(formatCacheAge(undefined, twoMinutesAgo)).toBe("2m ago")
  })

  it("formats durations, bytes, USD savings, percents, and categories", () => {
    expect(formatDurationSeconds(0)).toBe("Off")
    expect(formatDurationSeconds(45)).toBe("45s")
    expect(formatDurationSeconds(300)).toBe("5m")
    expect(formatDurationSeconds(7200)).toBe("2h")
    expect(formatDurationSeconds(86400)).toBe("1d")

    expect(formatBytes(512)).toBe("512 B")
    expect(formatBytes(2048)).toBe("2.0 KB")
    expect(formatBytes(3 * 1024 * 1024)).toBe("3.0 MB")
    expect(formatBytes(2 * 1024 * 1024 * 1024)).toBe("2.00 GB")

    expect(formatUsdSavings(null)).toBe("$0.00")
    expect(formatUsdSavings(0)).toBe("$0.00")
    expect(formatUsdSavings(0.0025)).toBe("$0.0025")
    expect(formatUsdSavings(1.25)).toBe("$1.25")

    expect(formatPercent(0.625)).toBe("62.5%")
    expect(formatPercent(2)).toBe("100.0%")
    expect(formatPercent(-0.2)).toBe("0.0%")

    expect(categoryLabel("evergreen")).toBe("Evergreen")
    expect(categoryLabel("semi_static")).toBe("Semi-static")
    expect(categoryLabel("dynamic")).toBe("Dynamic")
    expect(categoryLabel("realtime")).toBe("Realtime")
    expect(categoryLabel("custom")).toBe("custom")

    expect(categoryTone("evergreen")).toBe("success")
    expect(categoryTone("semi_static")).toBe("accent")
    expect(categoryTone("dynamic")).toBe("warning")
    expect(categoryTone("realtime")).toBe("danger")
    expect(categoryTone("other")).toBe("neutral")
  })
})
