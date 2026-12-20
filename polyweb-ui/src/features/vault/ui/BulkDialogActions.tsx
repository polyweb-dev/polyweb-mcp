import { Button } from "@/shared/ui/button"
import { FormActions } from "@/shared/ui/FormActions"

/** Footer shared by the bulk and keyless-defaults dialogs: Cancel plus the
 * create action, or Done plus a retry once a run has finished.
 * Retry shows only when a blocked write may succeed now; otherwise Done is the
 * primary action. Leaving is disabled while writes are pending.
 *
 * A run publishes one outcome per provider as it completes, so the presence of
 * outcome lines says nothing about whether the run is over. The footer follows
 * `settled`, which latches when a run ends, and keeps the submit button — and
 * its spinner — mounted while anything is pending. The shape therefore holds
 * steady through a first run and through a retry alike.
 */
export function BulkDialogActions({ settled, canRetry, pending, canSave, createLabel, onDismiss, onSave }: {
  /** True once a run has ended; false while one is still in flight. */
  settled: boolean
  canRetry: boolean
  pending: boolean
  canSave: boolean
  createLabel: string
  onDismiss: () => void
  onSave: () => void
}) {
  const showSave = !settled || canRetry || pending
  return (
    <FormActions>
      <Button type="button" variant={showSave ? "outline" : "default"} size="form" disabled={pending} onClick={onDismiss}>{settled ? "Done" : "Cancel"}</Button>
      {showSave && <Button type="button" size="form" pending={pending} disabled={pending || !canSave} onClick={onSave}>
        {settled ? "Retry remaining" : createLabel}
      </Button>}
    </FormActions>
  )
}
