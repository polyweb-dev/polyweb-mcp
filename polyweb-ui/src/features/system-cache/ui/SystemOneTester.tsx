import { useEffect, useRef, useState, type FormEvent } from "react"
import { classifySystemCacheQuery } from "@/domains/cache/api/systemCacheApi"
import type { CacheClassifyResponse, ClassifierBackendKind } from "@/domains/cache/model/systemCacheTypes"
import { errorMessage } from "@/shared/api/http"
import { formatCacheDuration, type CacheVolatilityTier } from "@/shared/lib/cacheProvenance"
import { AdvancedSection } from "@/shared/ui/AdvancedSection"
import { Button } from "@/shared/ui/button"
import { Tag, type TagTone } from "@/shared/ui/Tag"
import { TextField } from "@/shared/ui/TextField"
import { formatMs, humanizeCacheText } from "../model/systemCacheForm"

type ClassifyState = { kind: "idle" } | { kind: "running" } | { kind: "done"; result: CacheClassifyResponse } | { kind: "error"; message: string }
const CATEGORY_DISPLAY: Record<CacheVolatilityTier, readonly [string, TagTone]> = {
  realtime: ["Real-time", "warning"], dynamic: ["Dynamic", "accent"], semi_static: ["Semi-static", "seafoam"], evergreen: ["Evergreen", "success"],
}
const SOURCE_LABELS: Record<ClassifierBackendKind, string> = { heuristic: "Heuristic", systemone_http: "SystemOne HTTP", systemone_mock: "SystemOne Mock" }
function formatSummary(res: CacheClassifyResponse, label: string): string {
  const reason = res.reason.trim()
  if (/^fallback\b/i.test(reason)) return humanizeCacheText(reason).replace(/\b[a-z]+(?:_[a-z0-9]+)+\b/gi, (m) => m.replace(/_/g, " "))
  if (res.sub_category === "sensitive_or_pii") return "Flagged as sensitive or PII · caching disabled"
  const sub = res.sub_category ? ` (${humanizeCacheText(res.sub_category).replace(/_/g, " ").toLowerCase()})` : ""
  return res.source === "systemone_http" || /openrouter\s+jev|\b[a-z]+_[a-z]+\b/i.test(reason)
    ? `Classified as ${label}${sub} · ${Math.round(res.confidence * 100)}% confidence${res.cacheable ? "" : " · caching disabled"}`
    : humanizeCacheText(reason)
}
function renderResult(result: CacheClassifyResponse) {
  const [label, tone] = CATEGORY_DISPLAY[result.category], summary = formatSummary(result, label)
  const ttl = !result.cacheable || result.recommended_ttl_seconds <= 0 ? "No cache" : formatCacheDuration(result.recommended_ttl_seconds)
  return (
    <div role="status" className="space-y-2 border-t border-[var(--hairline)] pt-4">
      <div className="flex flex-wrap items-center gap-x-5 gap-y-2 text-[13px]">
        <Tag tone={tone}>{label}</Tag>
        <span><span className="text-[var(--muted)]">Suggested TTL </span><span className="tnum font-medium text-[var(--text-strong)]">{ttl}</span></span>
        <span><span className="text-[var(--muted)]">Source </span><span className="text-[var(--text-strong)]">{SOURCE_LABELS[result.source]}</span>{result.model && <span className="ml-1.5 font-mono text-[12px] text-[var(--muted)]">{result.model}</span>}</span>
        {result.inference_ms !== null && <span className="tnum text-[12px] text-[var(--muted)]">{formatMs(result.inference_ms)}</span>}
      </div>
      {summary && <p className="text-[12px] text-[var(--muted)]">{summary}</p>}
    </div>
  )
}
/** Progressively disclosed live query volatility classifier tester. */
export function SystemOneTester({ backend, disabled }: { backend: ClassifierBackendKind; disabled: boolean }) {
  const [query, setQuery] = useState(""), [state, setState] = useState<ClassifyState>({ kind: "idle" })
  const seqRef = useRef(0), running = state.kind === "running"
  useEffect(() => () => { seqRef.current += 1 }, [])
  const onSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    const trimmed = query.trim()
    if (!trimmed || disabled || running) return
    const seq = ++seqRef.current
    setState({ kind: "running" })
    void classifySystemCacheQuery({ query: trimmed, backend, operation: "search" }).then(
      (result) => { if (seqRef.current === seq) setState({ kind: "done", result }) },
      (err: unknown) => { if (seqRef.current === seq) setState({ kind: "error", message: humanizeCacheText(errorMessage(err, "Could not classify query")) }) },
    )
  }
  return (
    <AdvancedSection label="Test query volatility">
      <div className="fs-panel space-y-4 p-5">
        <form onSubmit={onSubmit} className="flex flex-col gap-3 sm:flex-row sm:items-end">
          <TextField id="cache-classify-query" label="Sample query" type="text" placeholder="python asyncio documentation" value={query} disabled={disabled || running} onChange={setQuery} className="flex-1" />
          <Button type="submit" size="form" variant="outline" pending={running} pendingLabel="Classifying…" disabled={disabled || !query.trim()}>Classify query</Button>
        </form>
        {state.kind === "error" && <p role="alert" className="text-[12px] text-[var(--status-danger)]">{state.message}</p>}
        {state.kind === "done" && renderResult(state.result)}
      </div>
    </AdvancedSection>
  )
}
