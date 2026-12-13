import { useEffect, useRef, useState } from "react"
import { cleanupSystemCache } from "@/domains/cache/api/systemCacheApi"
import type { CacheCleanupResult } from "@/domains/cache/model/systemCacheTypes"
import { errorMessage } from "@/shared/api/http"
import { AdvancedSection } from "@/shared/ui/AdvancedSection"
import { Button } from "@/shared/ui/button"
import { ConfirmDialog } from "@/shared/ui/ConfirmDialog"
import { NumericField } from "@/shared/ui/NumericField"
import { ADVANCED_NUMERIC_KEYS, NUMERIC_SPECS, humanizeCacheText } from "../model/systemCacheForm"
import type { SystemCacheController } from "../model/useSystemCacheController"

const plural = (n: number, one: string, many: string): string => `${n} ${n === 1 ? one : many}`
function formatCleanupFeedback(res: CacheCleanupResult): string {
  const evicted = res.evicted_removed + res.purged_removed, total = res.expired_removed + evicted
  if (total === 0) return res.vector_removed > 0 ? `Removed ${plural(res.vector_removed, "orphaned vector pointer", "orphaned vector pointers")}` : "No expired entries to remove"
  if (evicted === 0) return `Removed ${plural(res.expired_removed, "expired entry", "expired entries")}`
  return `Removed ${plural(total, "entry", "entries")} (${res.expired_removed} expired, ${evicted} evicted)`
}
/** Progressively disclosed capacity/timeout budgets and manual expired-entry maintenance sweep. */
export function SystemCacheAdvancedPanel({ ctrl }: { ctrl: SystemCacheController }) {
  const [confirmOpen, setConfirmOpen] = useState(false), [sweeping, setSweeping] = useState(false)
  const [sweepNotice, setSweepNotice] = useState<string | null>(null), [sweepError, setSweepError] = useState<string | null>(null)
  const seqRef = useRef(0)
  useEffect(() => () => { seqRef.current += 1 }, [])
  const runSweep = () => {
    if (sweeping || ctrl.busy) return
    const seq = ++seqRef.current
    setSweeping(true); setSweepError(null)
    void cleanupSystemCache().then(
      (res) => { if (seqRef.current === seq) { setSweepNotice(formatCleanupFeedback(res)); setConfirmOpen(false) } },
      (err: unknown) => { if (seqRef.current === seq) setSweepError(humanizeCacheText(errorMessage(err, "Could not sweep expired cache entries"))) },
    ).finally(() => { if (seqRef.current === seq) setSweeping(false) })
  }
  return (
    <AdvancedSection label="Capacity, timeouts & maintenance" forceOpen={ctrl.hasAdvancedError}>
      <div className="fs-panel space-y-5 p-5">
        <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
          {ADVANCED_NUMERIC_KEYS.map((k) => <NumericField key={k} id={NUMERIC_SPECS[k].id} label={NUMERIC_SPECS[k].label} hint={NUMERIC_SPECS[k].hint} min={NUMERIC_SPECS[k].min} step={1} value={ctrl.numericTexts[k]} disabled={ctrl.busy} error={ctrl.fieldErrors[k]} onChange={(t) => ctrl.setNumericText(k, t)} />)}
        </div>
        <div className="flex flex-wrap items-center justify-between gap-4 border-t border-[var(--hairline)] pt-4">
          <div className="min-w-0 space-y-1">
            <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Sweep expired entries</h4>
            <p className="text-[12px] text-[var(--muted)]">Remove expired cache entries and enforce storage capacity limits across all projects</p>
            {sweepNotice !== null && <p role="status" className="tnum text-[12px] text-[var(--status-healthy)]">{sweepNotice}</p>}
          </div>
          <Button type="button" size="form" variant="outline" disabled={ctrl.busy || sweeping} onClick={() => { setSweepError(null); setConfirmOpen(true) }}>Sweep expired entries</Button>
        </div>
      </div>
      <ConfirmDialog open={confirmOpen} title="Sweep expired cache entries" tone="default" pending={sweeping} error={sweepError} message="Remove expired cache records and evict entries over configured capacity limits across all projects. Pinned entries remain protected." confirmLabel="Sweep expired entries" onClose={() => { if (!sweeping) { setConfirmOpen(false); setSweepError(null) } }} onConfirm={runSweep} />
    </AdvancedSection>
  )
}
