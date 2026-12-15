import { useState, type ReactNode } from "react"
import { Button } from "./button"
import { FormActions } from "./FormActions"
import { Modal } from "./Modal"
import { ModalPlacementContext } from "./modalPlacement"

export interface ConfirmDialogProps {
  open: boolean
  title: ReactNode
  message: ReactNode
  confirmLabel: string
  pending: boolean
  onConfirm: () => void
  onClose: () => void
  /** A server refusal, shown inside the dialog instead of being lost. */
  error?: string | null
  /** `danger` (default) for destructive actions, `default` for the rest. */
  tone?: "danger" | "default"
}

interface DialogSnapshot {
  title: ReactNode
  message: ReactNode
  confirmLabel: string
  tone: "danger" | "default"
}

const DEFAULT_CONFIRM_LABEL = "Confirm"

function resolveConfirmLabel(label: string): string {
  return label.trim() ? label : DEFAULT_CONFIRM_LABEL
}

function sameSnapshot(a: DialogSnapshot | null, b: DialogSnapshot): boolean {
  return (
    a !== null &&
    a.title === b.title &&
    a.message === b.message &&
    a.confirmLabel === b.confirmLabel &&
    a.tone === b.tone
  )
}

/**
 * The one confirmation dialog: a short message, an optional error, Cancel
 * first and the confirm action last. Cancel takes the initial focus so Enter
 * never confirms a destructive action by accident. Retains the last open
 * content snapshot while the modal plays its exit animation so callers that
 * clear target state on close never flash empty titles or unnamed buttons.
 */
export function ConfirmDialog({
  open,
  title,
  message,
  confirmLabel,
  pending,
  onConfirm,
  onClose,
  error = null,
  tone = "danger",
}: ConfirmDialogProps) {
  const live: DialogSnapshot = {
    title,
    message,
    confirmLabel: resolveConfirmLabel(confirmLabel),
    tone,
  }
  const [retained, setRetained] = useState<DialogSnapshot | null>(null)
  if (open && !sameSnapshot(retained, live)) {
    setRetained(live)
  }
  const shown = open || retained === null ? live : retained

  return (
    // A confirmation always opens centred, even over a side panel.
    <ModalPlacementContext.Provider value="center">
    <Modal isOpen={open} onClose={onClose} title={shown.title} maxWidth="md">
      <div className="text-[13px] leading-5 text-[var(--text)]">{shown.message}</div>
      {error !== null && (
        <p role="alert" className="mt-3 text-[13px] text-[var(--status-danger)]">
          {error}
        </p>
      )}
      <FormActions>
        <Button type="button" size="form" variant="outline" autoFocus onClick={() => onClose()}>
          Cancel
        </Button>
        <Button
          type="button"
          size="form"
          variant={shown.tone === "danger" ? "destructive" : "default"}
          disabled={pending}
          onClick={() => onConfirm()}
        >
          {shown.confirmLabel}
        </Button>
      </FormActions>
    </Modal>
    </ModalPlacementContext.Provider>
  )
}
