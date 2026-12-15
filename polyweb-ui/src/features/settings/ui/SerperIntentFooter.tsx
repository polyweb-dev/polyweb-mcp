import { Button } from "@/shared/ui/button"
import { canProbe } from "../model/useSerperIntentController"
import type { SerperIntentController } from "../model/useSerperIntentController"
import { SerperIntentProbeBadge } from "./SerperIntentProbeBadge"

const INTENT_CONFLICT = "Settings changed since you opened them"

function renderConflict(intent: SerperIntentController) {
  return (
    <div role="alert" className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--hairline)] px-5 py-3 text-[13px] text-[var(--status-danger)]">
      <span>{INTENT_CONFLICT}</span>
      <Button size="form" variant="outline" onClick={intent.reload}>Reload settings</Button>
    </div>
  )
}

function renderStatus(intent: SerperIntentController) {
  if (intent.message !== null) return <p role="alert" className="text-[13px] text-[var(--status-danger)]">{intent.message}</p>
  if (intent.notice !== null) return <p role="status" className="text-[13px] text-[var(--muted)]">{intent.notice}</p>
  return null
}

function renderProbe(intent: SerperIntentController) {
  const testing = intent.probe.status === "testing"
  return (
    <>
      <Button
        type="button" size="form" variant="outline" disabled={intent.saving || testing || !canProbe(intent.errors)}
        aria-busy={testing || undefined} onClick={intent.test}
      >
        Test connection
      </Button>
      <SerperIntentProbeBadge state={intent.probe} />
    </>
  )
}

function renderActions(intent: SerperIntentController) {
  const saveBlocked = intent.update === null || intent.saving
  const discardBlocked = !intent.dirty || intent.saving
  return (
    <div className="flex items-center gap-2">
      <Button size="form" variant="outline" disabled={discardBlocked} onClick={intent.discard}>Discard</Button>
      <Button size="form" disabled={saveBlocked} pending={intent.saving} onClick={() => void intent.save()}>Save</Button>
    </div>
  )
}

/**
 * The section's own write point: probe the unsaved values, then Discard or
 * Save. Test connection shows only while routing is on.
 */
export function SerperIntentFooter({ intent }: { intent: SerperIntentController }) {
  const enabled = intent.form?.enabled === true
  return (
    <>
      {intent.conflict && renderConflict(intent)}
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-3 border-t border-[var(--hairline)] px-5 py-3">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-3">
          {enabled ? renderProbe(intent) : renderStatus(intent)}
        </div>
        <div className="ml-auto flex flex-wrap items-center justify-end gap-3">
          {enabled && renderStatus(intent)}
          {renderActions(intent)}
        </div>
      </div>
    </>
  )
}
