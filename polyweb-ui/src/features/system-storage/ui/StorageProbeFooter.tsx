import type { StorageProbeState } from "@/domains/storage"
import { Button } from "@/shared/ui/button"
import { FactList } from "@/shared/ui/FactList"
import { Tag } from "@/shared/ui/Tag"
import { probeFacts, probeSummary } from "../model/storageCatalog"
import { StorageProbeVerdict } from "./StorageProbeVerdict"

interface StorageProbeFooterProps {
  label: string
  state: StorageProbeState | undefined
  disabled: boolean
  onTest: () => void
}

/** Pre-flight test button with a one-line verdict and the probe's detailed facts. */
export function StorageProbeFooter({ label, state, disabled, onTest }: StorageProbeFooterProps) {
  const summary = probeSummary(state), testing = state?.status === "testing"
  const facts = state?.status === "done" ? probeFacts(state.result) : []
  return (
    <div className="space-y-3 border-t border-[var(--hairline)] pt-4">
      <div className="flex min-w-0 flex-wrap items-center gap-3">
        <Button type="button" size="form" variant="outline" disabled={disabled || testing} aria-busy={testing || undefined} onClick={onTest}>{label}</Button>
        {summary !== null && <StorageProbeVerdict summary={summary} />}
      </div>
      {facts.length > 0 && (
        <FactList
          label={`${label} results`}
          facts={facts.map((fact) => ({ label: fact.label, mono: fact.mono === true, value: fact.tone === undefined ? fact.value : <Tag tone={fact.tone} className={fact.mono === true ? "font-mono" : undefined}>{fact.value}</Tag> }))}
        />
      )}
    </div>
  )
}
