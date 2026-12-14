import { providerTypeName } from "@/domains/providers"
import { Button } from "@/shared/ui/button"
import { FormActions } from "@/shared/ui/FormActions"
import { Modal } from "@/shared/ui/Modal"

/** Shown when the pool or key saved but its balance-only connection could not be created. */
export function BalanceNotSaved({ provider, saved, onClose }: {
  provider: string
  /** What did save, e.g. "The pool" or "The key". */
  saved: string
  onClose: () => void
}) {
  const name = providerTypeName(provider)
  return <Modal isOpen onClose={onClose} title={`${name} balance not connected`} maxWidth="md">
    <div className="text-[13px] leading-5 text-[var(--text)]">
      {`${saved} is saved, but the ${name} balance connection did not save. You can connect it later.`}
    </div>
    <FormActions><Button type="button" size="form" autoFocus onClick={() => onClose()}>OK</Button></FormActions>
  </Modal>
}
