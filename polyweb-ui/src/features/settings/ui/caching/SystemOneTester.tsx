import { useEffect, useRef, useState } from "react"
import {
  categoryLabel,
  categoryTone,
  classifyQuerySystemOne,
  formatDurationSeconds,
  formatSubCategory,
} from "@/domains/cache"
import type { ClassificationResult, ClassifierBackendKind } from "@/domains/cache"
import { Button } from "@/shared/ui/button"
import { Tag } from "@/shared/ui/Tag"

const SAMPLE_QUERIES = [
  "python asyncio gather documentation",
  "AAPL stock price right now",
  "best rust web framework 2026",
  "latest kubernetes 1.32 release notes",
] as const

function useSystemOneClassify(backend: ClassifierBackendKind) {
  const [testing, setTesting] = useState(false)
  const [result, setResult] = useState<ClassificationResult | null>(null)
  const [error, setError] = useState<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const seqRef = useRef(0)

  useEffect(() => () => abortRef.current?.abort(), [])

  const runClassify = async (input: string) => {
    const trimmed = input.trim()
    if (!trimmed) return
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    const seq = ++seqRef.current
    setTesting(true)
    setError(null)
    try {
      const next = await classifyQuerySystemOne(trimmed, backend, controller.signal)
      if (seqRef.current === seq) setResult(next)
    } catch {
      if (seqRef.current === seq && !controller.signal.aborted) {
        setError("Classification probe failed. Check the classifier configuration.")
      }
    } finally {
      if (seqRef.current === seq) setTesting(false)
    }
  }

  return { testing, result, error, runClassify }
}

/**
 * Interactive SystemOne volatility classification preview widget allowing operators
 * to test how queries map into evergreen, semi-static, dynamic, or realtime TTLs.
 */
export function SystemOneTester({ backend }: { backend: ClassifierBackendKind }) {
  const [query, setQuery] = useState("python asyncio gather documentation")
  const { testing, result, error, runClassify } = useSystemOneClassify(backend)
  const ttlSummary = result
    ? result.cacheable
      ? formatDurationSeconds(result.recommendedTtlSeconds)
      : "Bypass"
    : ""

  return (
    <div className="space-y-3 rounded-md border border-[var(--border-subtle)] bg-[var(--surface)] p-3.5">
      <div className="space-y-1.5">
        <span className="block text-[12px] font-medium text-[var(--text-strong)]">
          Test SystemOne query classification
        </span>
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-[11px] text-[var(--muted)]">Try:</span>
          {SAMPLE_QUERIES.map((sample) => (
            <button
              key={sample}
              type="button"
              onClick={() => {
                setQuery(sample)
                void runClassify(sample)
              }}
              className="rounded border border-[var(--border-subtle)] bg-[var(--elevated)] px-2 py-0.5 text-[11px] text-[var(--muted)] transition-colors hover:border-[var(--signal)] hover:text-[var(--text-strong)]"
            >
              {sample}
            </button>
          ))}
        </div>
      </div>

      <div className="flex items-center gap-2">
        <input
          type="text"
          maxLength={2000}
          aria-label="Sample query for volatility classification"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") {
              event.preventDefault()
              void runClassify(query)
            }
          }}
          placeholder="Enter a search query to preview its volatility tier and TTL…"
          className="fs-input flex-1 text-[12px]"
        />
        <Button
          type="button"
          size="form"
          variant="outline"
          disabled={testing || query.trim() === ""}
          onClick={() => void runClassify(query)}
        >
          {testing ? "Classifying…" : "Classify"}
        </Button>
      </div>

      {error && (
        <p role="alert" className="text-[12px] text-[var(--status-danger)]">
          {error}
        </p>
      )}

      {result && (
        <div className="flex flex-wrap items-center gap-2.5 rounded border border-[var(--hairline)] bg-[var(--elevated)] px-3 py-2 text-[12px]">
          <Tag tone={categoryTone(result.category)}>{categoryLabel(result.category)}</Tag>
          <span className="font-medium text-[var(--text)]">
            {formatSubCategory(result.subCategory)}
          </span>
          <span className="tnum text-[var(--text-strong)]">· TTL {ttlSummary}</span>
          <span className="tnum text-[var(--muted)]">
            · Confidence {Math.round(result.confidence * 100)}%
          </span>
          <span className="text-[var(--muted)]">· {result.reason}</span>
        </div>
      )}
    </div>
  )
}
