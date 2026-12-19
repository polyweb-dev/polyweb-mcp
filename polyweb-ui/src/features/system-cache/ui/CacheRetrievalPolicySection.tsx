import { useEffect, useRef } from "react"
import { CACHE_RETRIEVAL_MODES } from "@/domains/cache"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { Select } from "@/shared/ui/select"
import { RETRIEVAL_MODE_OPTIONS, pickEnum } from "../model/systemCacheForm"
import { useSystemCacheController, type SystemCacheController } from "../model/useSystemCacheController"
import { CacheControllerAlerts } from "./CacheControllerAlerts"
import { CachePrerequisiteChips } from "./CachePrerequisiteChips"
import { SystemCacheAdvancedPanel } from "./SystemCacheAdvancedPanel"

const STRATEGY_ID = "cache-retrieval-mode"

function pendingText(changeCount: number, invalidCount: number): string {
  if (invalidCount > 0) return `${invalidCount} ${invalidCount === 1 ? "field" : "fields"} to fix`
  return `${changeCount} unsaved ${changeCount === 1 ? "change" : "changes"}`
}

/** Inline save point, so it never stacks on the Storage page's own fixed save bar. */
function renderSaveRow(ctrl: SystemCacheController) {
  if (ctrl.changeCount === 0 && ctrl.invalidCount === 0) return null
  return (
    <div role="region" aria-label="Unsaved cache policy changes" className="fs-panel flex flex-wrap items-center justify-end gap-4 px-5 py-3">
      <span className="tnum text-[13px] text-[var(--muted)]">{pendingText(ctrl.changeCount, ctrl.invalidCount)}</span>
      <div className="flex items-center gap-2">
        <Button type="button" size="form" variant="outline" disabled={ctrl.busy} onClick={ctrl.discard}>Discard</Button>
        <Button type="button" size="form" disabled={ctrl.busy} aria-busy={ctrl.saving || undefined} onClick={ctrl.save}>Save cache policy</Button>
      </div>
    </div>
  )
}

interface CacheRetrievalPolicySectionProps {
  modelsPath: string
  /** Each change after mount reloads the policy and its prerequisites: the host page's Refresh or a saved vector store. */
  reloadToken?: number
}

/** System-wide default cache retrieval policy with live prerequisites, plus capacity budgets and the maintenance sweep. */
export function CacheRetrievalPolicySection({ modelsPath, reloadToken = 0 }: CacheRetrievalPolicySectionProps) {
  const ctrl = useSystemCacheController("Cache policy saved")
  const { current, reload } = ctrl
  const seenToken = useRef(reloadToken)
  useEffect(() => { if (seenToken.current !== reloadToken) { seenToken.current = reloadToken; reload() } }, [reloadToken, reload])
  return (
    <div className="space-y-6">
      <section aria-label="Cache retrieval policy" className="fs-panel space-y-5 p-5">
        <div className="border-b border-[var(--hairline)] pb-3">
          <h3 className="fs-section-title">Cache retrieval policy</h3>
          <p className="mt-0.5 text-[12px] text-[var(--muted)]">System-wide default for how every project matches cached results</p>
        </div>
        <CacheControllerAlerts ctrl={ctrl} loadingText="Loading retrieval policy…" loadErrorText="Could not load the cache retrieval policy" />
        {current !== null && (
          <>
            <Field id={STRATEGY_ID} label="Retrieval strategy" className="max-w-md">
              <Select
                id={STRATEGY_ID} ariaLabel="Retrieval strategy" align="start" value={current.retrieval_mode} options={RETRIEVAL_MODE_OPTIONS} disabled={ctrl.busy}
                renderValue={(selected) => <span className="truncate">{RETRIEVAL_MODE_OPTIONS.find((o) => o.value === selected)?.label ?? selected}</span>}
                onValueChange={(next) => { const mode = pickEnum(CACHE_RETRIEVAL_MODES, next); if (mode) ctrl.patchConfig({ retrieval_mode: mode }) }}
              />
            </Field>
            <CachePrerequisiteChips config={current} modelsPath={modelsPath} />
          </>
        )}
      </section>
      {current !== null && <SystemCacheAdvancedPanel key={`advanced-${ctrl.refreshGen}`} ctrl={ctrl} />}
      {renderSaveRow(ctrl)}
    </div>
  )
}
