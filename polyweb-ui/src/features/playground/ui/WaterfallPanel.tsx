import { useState } from "react"
import { RotateCcw } from "lucide-react"
import type { ProviderWaterfallItem } from "@/domains/execution"
import { providerIdentity } from "@/domains/providers"
import type { ResponseCacheInfo } from "@/shared/lib/cacheProvenance"
import { Button } from "@/shared/ui/button"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import {
  LatencyWaterfall,
  LatencyWaterfallValue,
  type LatencyWaterfallRow,
} from "@/shared/ui/LatencyWaterfall"

const OUTCOME_COLORS: Record<ProviderWaterfallItem["status"], string> = {
  success: "var(--signal)",
  failed: "var(--status-danger)",
  rate_limited: "var(--status-warning)",
  skipped: "var(--muted)",
}

function axisTotal(waterfall: readonly ProviderWaterfallItem[]): number {
  if (waterfall.length === 0) return 1
  return Math.max(1, ...waterfall.map((item) => item.latencyMs))
}

function toRow(item: ProviderWaterfallItem): LatencyWaterfallRow {
  const identity = providerIdentity(item.providerId)
  const succeeded = item.status === "success"
  return {
    id: item.providerId,
    label: (
      <ProviderBadge
        providerId={identity.id}
        name={identity.name}
        className="text-[12px] font-medium text-[var(--text)]"
        logoClassName="size-3.5"
      />
    ),
    // Execution rows carry no span offsets: the fan-out starts each provider at
    // the request, so every lane begins at zero on the shared axis.
    segments: [{ offsetMs: 0, durationMs: item.latencyMs, color: OUTCOME_COLORS[item.status] }],
    value: (
      <LatencyWaterfallValue
        durationMs={item.latencyMs}
        resultCount={succeeded ? item.resultsCount : null}
        outcome={succeeded ? undefined : item.status}
      />
    ),
  }
}

function cacheLookupRow(waterfall: readonly ProviderWaterfallItem[]): LatencyWaterfallRow {
  const latencyMs = waterfall[0]?.latencyMs ?? 0
  return {
    id: "cache-lookup",
    label: (
      <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-[var(--text)]">
        <span className="size-2 shrink-0 rounded-full bg-[var(--accent-seafoam)]" aria-hidden="true" />
        Cache lookup
      </span>
    ),
    segments: [{ offsetMs: 0, durationMs: latencyMs, color: "var(--accent-seafoam)" }],
    value: <LatencyWaterfallValue durationMs={latencyMs} resultCount={waterfall[0]?.resultsCount ?? null} />,
  }
}

/** Waterfall latency diagnostics for the executed provider fan-out. */
export function WaterfallPanel({ waterfall, cache }: { waterfall: ProviderWaterfallItem[]; cache?: ResponseCacheInfo }) {
  const isLocalCacheHit =
    cache?.cached === true &&
    cache.liveItemCount === 0 &&
    cache.tier !== "upstream" &&
    cache.origin !== "upstream"
  const hasDetailedTrace = !isLocalCacheHit && waterfall.length > 1
  const rows = isLocalCacheHit ? [cacheLookupRow(waterfall)] : waterfall.map(toRow)
  // Each new answer replays once; Replay re-mounts the bars to play it again.
  const [replays, setReplays] = useState(0)

  return (
    <div className="min-w-0 space-y-3 rounded-lg border border-[var(--border-subtle)] bg-[var(--elevated)] p-4">
      <div className="flex flex-wrap items-center justify-between gap-2 text-[13px]">
        <span className="font-medium text-[var(--text-strong)]">Execution waterfall</span>
        <span className="flex items-center gap-2">
          {hasDetailedTrace && (
            <span className="text-[12px] text-[var(--muted)]">Timed per provider</span>
          )}
          <Button type="button" variant="ghost" size="sm" className="text-[var(--muted)]" onClick={() => setReplays((count) => count + 1)}>
            <RotateCcw aria-hidden="true" />
            Replay
          </Button>
        </span>
      </div>

      <LatencyWaterfall
        key={replays}
        replay
        rows={rows}
        totalMs={axisTotal(waterfall)}
        ariaLabel="Provider latency waterfall"
        compactRuler
      />
    </div>
  )
}
