import { Button } from "@/shared/ui/button"
import { FormActions } from "@/shared/ui/FormActions"

/** Footer shared by the bulk and keyless-defaults dialogs: Cancel plus the
 * create action, or Done plus a retry once a run has produced outcome lines.
 * Retry shows only when a blocked write may succeed now; otherwise Done is the
 * primary action. Leaving is disabled while writes are pending.
 */
export function BulkDialogActions({ attempted, canRetry, pending, canSave, createLabel, onDismiss, onSave }: {
  attempted: boolean
  canRetry: boolean
  pending: boolean
  canSave: boolean
  createLabel: string
  onDismiss: () => void
  onSave: () => void
}) {
  const showSave = !attempted || canRetry
  return (
    <FormActions>
      <Button type="button" variant={showSave ? "outline" : "default"} size="form" disabled={pending} onClick={onDismiss}>{attempted ? "Done" : "Cancel"}</Button>
      {showSave && <Button type="button" size="form" pending={pending} disabled={pending || !canSave} onClick={onSave}>
        {attempted ? "Retry remaining" : createLabel}
      </Button>}
    </FormActions>
  )
}
