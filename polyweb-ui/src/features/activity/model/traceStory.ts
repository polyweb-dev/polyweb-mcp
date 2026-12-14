import { deriveProviderAttempts } from "@/domains/activity"
import type { TraceDetail, TraceProviderAttempt } from "@/domains/activity"
import { providerIdentity } from "@/domains/providers"
import { formatCacheSavingsUsd, isCacheHitTier } from "@/shared/lib/cacheProvenance"
import { formatLatency } from "@/shared/lib/formatTime"

function failedText(attempt: TraceProviderAttempt): string {
  return /rate.?limit/i.test(`${attempt.error?.type ?? ""} ${attempt.error?.message ?? ""}`)
    ? `${attempt.providerLabel} was rate-limited`
    : `${attempt.providerLabel} failed`
}

function cachedStory(trace: TraceDetail): string {
  const saved = (trace.cacheSavingsUsd ?? 0) > 0 ? `, saving ${formatCacheSavingsUsd(trace.cacheSavingsUsd)}` : ""
  const source = trace.cacheSourceProvider ? ` (first answered by ${providerIdentity(trace.cacheSourceProvider).name})` : ""
  return `Answered from the cache in ${formatLatency(trace.durationMs)}${source}${saved}, so no provider was called.`
}

/**
 * One plain sentence on how a call was answered, read only from the recorded
 * spans: which providers failed or were rate-limited first, who answered and
 * how fast, or that the cache answered and what it saved.
 */
export function traceStory(trace: TraceDetail): string | null {
  if (isCacheHitTier(trace.cacheHitTier)) return cachedStory(trace)
  const attempts = deriveProviderAttempts(trace.stages, trace.provider)
  if (attempts.length === 0) return null
  const answered = attempts.filter((attempt) => attempt.outcome !== "error")
  const failed = attempts.filter((attempt) => attempt.outcome === "error")
  if (answered.length === 0) return `No provider answered: ${failed.map(failedText).join(", ")}.`
  if (answered.length > 1) {
    return `${answered.length} providers answered in parallel and their results were merged in ${formatLatency(trace.durationMs)}.`
  }
  const winner = answered[0] as TraceProviderAttempt
  const lead = failed.length > 0 ? `${failed.map(failedText).join(", ")}, so ` : ""
  const results = winner.resultCount === null ? "" : ` with ${winner.resultCount} result${winner.resultCount === 1 ? "" : "s"}`
  return `${lead}${winner.providerLabel} answered in ${formatLatency(winner.durationMs)}${results}.`
}
