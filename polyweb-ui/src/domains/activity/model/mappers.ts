/**
 * Wire -> domain decoding for traces. Every payload is treated as `unknown`
 * and validated before it reaches a view: identifiers must be canonical
 * 32-character trace / 16-character span hex, timestamps must parse, and
 * durations/counts must be finite non-negative numbers. A row that does not
 * decode is dropped from the list; a detail payload that has no usable
 * identifier or timing raises `TraceDecodeError`.
 */

import { normalizeUnitKind } from "@/shared/api/units"
import { isCacheMode, parseCacheHitTier, parseCacheOrigin, parseCacheVolatilityTier } from "@/shared/lib/cacheProvenance"
import { displayNameFromProfile } from "@/shared/lib/identity"
import { ENVELOPE_TOLERANCE_MS, deriveEnvelope } from "./traceTiming"
import type { SpanEnvelope, SpanTiming } from "./traceTiming"
import type {
  TraceActor,
  TraceDetail,
  TraceError,
  TraceEvent,
  TraceOperation,
  TraceOutcome,
  TraceOutput,
  TraceRouting,
  TraceSearchResult,
  TraceSpanKind,
  TraceStage,
  TraceSummary,
} from "./types"

const TRACE_ID = /^[0-9a-f]{32}$/
const SPAN_ID = /^[0-9a-f]{16}$/
const NONNEG_DECIMAL = /^\d+(?:\.\d+)?$/
const OPERATIONS: readonly TraceOperation[] = ["search", "fetch"]
const OUTCOMES: readonly TraceOutcome[] = ["success", "partial", "error"]
const KINDS: readonly TraceSpanKind[] = ["internal", "server", "client"]
const ACTOR_TYPES = ["human", "project_api_key"] as const

export class TraceDecodeError extends Error {
  constructor(message: string) {
    super(message)
    this.name = "TraceDecodeError"
  }
}

function asRecord(value: unknown): Record<string, unknown> | null {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null
  return value as Record<string, unknown>
}

function asString(value: unknown): string | null {
  return typeof value === "string" ? value : null
}

function asCount(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? Math.round(value)
    : null
}

function asTimestamp(value: unknown): string | null {
  const text = asString(value)
  if (text === null || Number.isNaN(Date.parse(text))) return null
  return text
}

function asOperation(value: unknown): TraceOperation | null {
  return OPERATIONS.find((operation) => operation === value) ?? null
}

function asOutcome(value: unknown): TraceOutcome {
  return OUTCOMES.find((outcome) => outcome === value) ?? "error"
}

function asKind(value: unknown): TraceSpanKind {
  return KINDS.find((kind) => kind === value) ?? "internal"
}

function asOptionalText(value: unknown): string | null {
  if (value === undefined || value === null) return null
  return typeof value === "string" ? value : null
}

/**
 * Decode the trace actor: human rows resolve the saved profile through the
 * shared fallback (full name, then username); the payload's `email`, if any,
 * is deliberately never read. API-key rows carry the key name and prefix and
 * never borrow a human profile. Unknown actor fields stay `null`; wrong types
 * drop to `null` rather than failing the row, so older payloads still decode.
 */
function mapTraceActor(record: Record<string, unknown>): TraceActor {
  const kind = (ACTOR_TYPES as readonly string[]).includes(record.actor_type as string)
    ? (record.actor_type as TraceActor["kind"])
    : null
  if (kind === "project_api_key") {
    return {
      kind,
      actorId: null,
      displayName: null,
      apiKeyName: asNonBlankText(record.api_key_name),
      apiKeyPrefix: asNonBlankText(record.api_key_prefix),
    }
  }
  const actorId =
    kind === "human"
      ? (asNonBlankText(record.actor_id) ?? asNonBlankText(record.user_id))
      : null
  return {
    kind,
    actorId,
    displayName: displayNameFromProfile({
      username: asOptionalText(record.username),
      first_name: asOptionalText(record.first_name),
      last_name: asOptionalText(record.last_name),
    }),
    apiKeyName: null,
    apiKeyPrefix: null,
  }
}

function asNonBlankText(value: unknown): string | null {
  const text = asOptionalText(value)
  return text === null || text.trim() === "" ? null : text
}

const optional = <T>(value: T | null): T | undefined => value ?? undefined

function asNonNegNumber(value: unknown): number | undefined {
  const num = typeof value === "number" ? value : typeof value === "string" && value.trim() !== "" ? Number(value) : Number.NaN
  return Number.isFinite(num) && num >= 0 ? num : undefined
}

function asUnitInterval(value: unknown): number | undefined {
  const num = asNonNegNumber(value)
  return num !== undefined && num <= 1 ? num : undefined
}

const compact = <T extends object>(fields: T): T =>
  Object.fromEntries(Object.entries(fields).filter(([, value]) => value !== undefined)) as T

function outputCacheMeta(record: Record<string, unknown>) {
  return compact({
    cacheHitTier: parseCacheHitTier(asString(record.cache_hit_tier)),
    cachedAt: optional(asTimestamp(record.cached_at)),
    cacheAgeSeconds: optional(asCount(record.cache_age_seconds)),
    cacheCategory: parseCacheVolatilityTier(asString(record.cache_category)),
  })
}

function summaryCacheMeta(record: Record<string, unknown>) {
  const base = outputCacheMeta(record)
  const explicitOrigin = parseCacheOrigin(asString(record.cache_origin))
  const cacheOrigin = explicitOrigin ?? (base.cacheHitTier === "upstream" ? "upstream" : undefined)
  return compact({
    ...base,
    cacheOrigin,
    cacheTtlRemainingSeconds: optional(asCount(record.cache_ttl_remaining_seconds)),
    cacheSavingsUsd: asNonNegNumber(record.cache_savings_usd ?? record.cache_saved_cost_usd),
    cacheBypassReason: optional(asNonBlankText(record.cache_bypass_reason)),
    cacheSimilarity: asUnitInterval(record.cache_similarity),
    cacheSourceProvider: optional(asNonBlankText(record.cache_source_provider)),
    cacheMode: isCacheMode(record.cache_mode) ? record.cache_mode : undefined,
  })
}

function summaryBillingMeta(record: Record<string, unknown>) {
  const nativeUnits = asNonNegNumber(record.native_units)
  const unitKind = normalizeUnitKind(record.unit_kind)
  const retryCount = asCount(record.retry_count)
  return compact({
    nativeUnits: nativeUnits !== undefined ? nativeUnits : undefined,
    unitKind: unitKind ?? undefined,
    costEstimated: record.cost_estimated === true ? true : undefined,
    retryCount: retryCount !== null && retryCount > 0 ? retryCount : undefined,
    pendingMetering: record.pending_metering === true ? true : undefined,
  })
}

function itemCacheMeta(record: Record<string, unknown>) {
  return compact({
    cached: typeof record.cached === "boolean" ? record.cached : undefined,
    cacheTier: parseCacheHitTier(asString(record.cache_tier)),
    cachedAt: optional(asTimestamp(record.cached_at)),
    cacheAgeSeconds: optional(asCount(record.cache_age_seconds)),
  })
}

function asOptionalBoolean(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null
}

function asCostUsd(value: unknown): string | null {
  if (typeof value === "string") {
    const trimmed = value.trim()
    return NONNEG_DECIMAL.test(trimmed) ? trimmed : null
  }
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? String(value) : null
}

function asRouting(value: unknown): TraceRouting | null {
  const record = asRecord(value)
  const mode = asNonBlankText(record?.mode)?.trim() ?? null
  if (record === null || mode === null) return null
  const providers = Array.isArray(record.providers)
    ? record.providers
        .filter((item): item is string => typeof item === "string" && item.trim() !== "")
        .map((item) => item.trim())
    : []
  return { mode, providers, fallback: record.fallback !== false }
}

function asNonEmptyRecord(value: unknown): Record<string, unknown> | null {
  const record = asRecord(value)
  return record !== null && Object.keys(record).length > 0 ? record : null
}

function asError(value: unknown): TraceError | null {
  const record = asRecord(value)
  if (record === null) return null
  const type = asString(record.type)
  const message = asString(record.message)
  if (type === null && message === null) return null
  const resolved = type ?? "error"
  return { type: resolved, message: message ?? resolved }
}

const CANONICAL_PROVIDER_LABELS: Readonly<Record<string, string>> = {
  scrapecreators: "ScrapeCreators",
}

function providerLabel(provider: string | null): string {
  if (provider === null || provider === "") return "—"
  if (provider === "aggregated") return "All providers"
  const canonical = CANONICAL_PROVIDER_LABELS[provider.toLowerCase()]
  if (canonical !== undefined) return canonical
  return provider.charAt(0).toUpperCase() + provider.slice(1)
}

/** Display label for a provider id known outside a summary (e.g. a span). */
export function traceProviderLabel(provider: string | null): string {
  return providerLabel(provider)
}

/** Decode one list row; `null` means the payload was not a usable summary. */
export function mapTraceSummary(payload: unknown): TraceSummary | null {
  const record = asRecord(payload)
  if (record === null) return null
  const traceId = asString(record.trace_id)
  const startedAt = asTimestamp(record.started_at)
  const durationMs = asCount(record.duration_ms)
  if (traceId === null || !TRACE_ID.test(traceId)) return null
  if (startedAt === null || durationMs === null) return null
  const provider = asNonBlankText(record.provider)?.trim() ?? null
  return {
    traceId,
    requestId: asNonBlankText(record.request_id)?.trim() ?? null,
    operation: asOperation(record.operation),
    startedAt,
    durationMs,
    provider,
    providerLabel: providerLabel(provider),
    outcome: asOutcome(record.outcome),
    resultCount: asCount(record.result_count),
    error: asError(record.error),
    billed: asOptionalBoolean(record.billed),
    costUsd: asCostUsd(record.cost_usd),
    routing: asRouting(record.routing),
    providerOptions: asNonEmptyRecord(record.provider_options),
    actor: mapTraceActor(record),
    ...summaryBillingMeta(record),
    ...summaryCacheMeta(record),
  }
}

/** One decoded list page: the rows plus the opaque cursor of the next page. */
export interface TracePage {
  items: TraceSummary[]
  nextCursor: string | null
}

/** Decode one list page; a missing or empty cursor means the last page. */
export function mapTracePage(payload: unknown): TracePage {
  const cursor = asString(asRecord(payload)?.next_cursor)
  return { items: mapTraceList(payload), nextCursor: cursor === null || cursor === "" ? null : cursor }
}

/** Decode the list payload, ignoring rows that fail validation. */
export function mapTraceList(payload: unknown): TraceSummary[] {
  const items = asRecord(payload)?.items
  if (!Array.isArray(items)) {
    throw new TraceDecodeError("trace list response is not a list of traces")
  }
  const summaries: TraceSummary[] = []
  for (const item of items) {
    const summary = mapTraceSummary(item)
    if (summary !== null) summaries.push(summary)
  }
  return summaries
}

/**
 * Safe decoder for a list of normalized search results. Shared by the root
 * output and by per-provider response events so both keep the same validation
 * and the same original ordering.
 */
export function decodeSearchResults(value: unknown): TraceSearchResult[] {
  if (!Array.isArray(value)) return []
  const results: TraceSearchResult[] = []
  for (const item of value) {
    const record = asRecord(item)
    const url = asString(record?.url)
    if (record === null || url === null) continue
    results.push({
      title: asString(record.title) ?? url,
      url,
      snippet: asString(record.snippet) ?? "",
      source: asString(record.source),
      score: typeof record.score === "number" ? record.score : null,
      ...itemCacheMeta(record),
    })
  }
  return results
}

function mapOutput(value: unknown): TraceOutput | null {
  const record = asRecord(value)
  if (record === null) return null
  const cacheMeta = outputCacheMeta(record)
  if (record.kind === "search_results") {
    return {
      kind: "search_results",
      query: asString(record.query) ?? "",
      results: decodeSearchResults(record.results),
      ...cacheMeta,
    }
  }
  if (record.kind === "fetch_document") {
    const content = asString(record.content) ?? ""
    return {
      kind: "fetch_document",
      url: asString(record.url) ?? "",
      title: asString(record.title),
      content,
      contentLength: asCount(record.content_length) ?? content.length,
      truncated: record.truncated === true,
      ...cacheMeta,
    }
  }
  return null
}

function mapEvents(value: unknown): TraceEvent[] {
  if (!Array.isArray(value)) return []
  const events: TraceEvent[] = []
  for (const item of value) {
    const record = asRecord(item)
    const name = asString(record?.name)
    const timestamp = asTimestamp(record?.timestamp)
    if (record === null || name === null || timestamp === null) continue
    events.push({
      name,
      timestamp,
      // Kept structured: a provider response event carries `result_count` and
      // the per-provider `results`, which the derivations decode in place.
      attributes: asRecord(record.attributes) ?? {},
    })
  }
  return events
}

function readSpanTiming(item: unknown): SpanTiming | null {
  const record = asRecord(item)
  if (record === null) return null
  const spanId = asString(record.span_id)
  const name = asString(record.name)
  if (spanId === null || !SPAN_ID.test(spanId) || name === null) return null
  const startedAt = asTimestamp(record.started_at) ?? ""
  const startMs = Date.parse(startedAt)
  if (Number.isNaN(startMs)) {
    return { record, spanId, name, startedAt, startMs, endMs: Number.NaN, inconsistent: false }
  }
  const endedAt = asTimestamp(record.ended_at)
  const endMs = endedAt === null ? startMs + (asCount(record.duration_ms) ?? 0) : Date.parse(endedAt)
  return { record, spanId, name, startedAt, startMs, endMs, inconsistent: endMs < startMs }
}

function readSpanTimings(value: unknown): SpanTiming[] {
  if (!Array.isArray(value)) return []
  const timings: SpanTiming[] = []
  for (const item of value) {
    const timing = readSpanTiming(item)
    if (timing !== null) timings.push(timing)
  }
  return timings
}

/**
 * Envelope total a root stage must span, or null when it keeps its own span.
 *
 * A root that is corrupt or shorter than the work under it spans the whole
 * envelope instead, so the child bars stay inside the root bar.
 */
function envelopeCoverMs(
  timing: SpanTiming,
  envelope: SpanEnvelope | null,
  isRoot: boolean,
  recorded: number
): number | null {
  const covers =
    envelope !== null &&
    isRoot &&
    (timing.inconsistent || envelope.spansTotalMs - recorded >= ENVELOPE_TOLERANCE_MS)
  return covers ? envelope.totalMs : null
}

function mapStages(timings: readonly SpanTiming[], envelope: SpanEnvelope | null, traceStart: number): TraceStage[] {
  const origin = envelope === null ? traceStart : envelope.startMs
  const spanIds = new Set(timings.map((timing) => timing.spanId))
  const stages: TraceStage[] = []
  for (const timing of timings) {
    const { record } = timing
    const parentSpanId = asString(record.parent_span_id)
    const recorded = asCount(record.duration_ms) ?? 0
    const isRoot = parentSpanId === null || !spanIds.has(parentSpanId)
    const coverMs = envelopeCoverMs(timing, envelope, isRoot, recorded)
    stages.push({
      spanId: timing.spanId,
      parentSpanId,
      name: timing.name,
      label: asString(record.stage) ?? "Stage",
      providerId: asString(record.provider),
      kind: asKind(record.kind),
      startedAt: timing.startedAt,
      durationMs: coverMs === null ? recorded : Math.max(recorded, coverMs),
      offsetMs: coverMs !== null || Number.isNaN(timing.startMs) ? 0 : Math.max(0, timing.startMs - origin),
      outcome: asOutcome(record.outcome),
      error: asError(record.error),
      events: mapEvents(record.events),
    })
  }
  return stages
}

function inferredProviderOf(summary: TraceSummary, stages: readonly TraceStage[]): string | null {
  if (summary.provider !== null) return summary.provider
  for (let index = stages.length - 1; index >= 0; index -= 1) {
    const stage = stages[index]
    if (stage?.name === "polyweb.provider" && stage.providerId) return stage.providerId
  }
  return null
}

/**
 * Decode one detail payload; throws when the summary itself is unusable.
 *
 * The timeline is scaled to the envelope of all recorded spans, not to the
 * root alone: a root stored with `ended_at` before `started_at` (duration 0)
 * would otherwise collapse the axis to 0..1 ms and make every child bar and
 * phase total meaningless. When the root is shorter than that envelope the
 * envelope duration becomes the total latency.
 */
export function mapTraceDetail(payload: unknown): TraceDetail {
  const summary = mapTraceSummary(payload)
  if (summary === null) {
    throw new TraceDecodeError("trace detail is missing a valid identifier or timing")
  }
  const record = asRecord(payload) ?? {}
  const timings = readSpanTimings(record.spans)
  const summaryStartMs = Date.parse(summary.startedAt)
  const envelope = deriveEnvelope(timings, { startedAt: summary.startedAt, startMs: summaryStartMs })
  const earlierStart = envelope !== null && envelope.startMs < summaryStartMs
  const rootShort =
    envelope !== null && envelope.spansTotalMs - summary.durationMs >= ENVELOPE_TOLERANCE_MS
  const durationMs = rootShort ? envelope.spansTotalMs : summary.durationMs
  const stages = mapStages(timings, envelope, summaryStartMs)
  const inferredProvider = inferredProviderOf(summary, stages)
  return {
    ...summary,
    provider: inferredProvider,
    providerLabel: providerLabel(inferredProvider),
    // Event offsets and "Started at" follow the corrected start.
    startedAt: earlierStart ? envelope.startedAt : summary.startedAt,
    durationMs,
    input: asString(record.input),
    output: mapOutput(record.output),
    requestOptions: asNonEmptyRecord(record.request_options),
    stages,
    totalMs: Math.max(durationMs, envelope?.totalMs ?? 0, 1),
  }
}
