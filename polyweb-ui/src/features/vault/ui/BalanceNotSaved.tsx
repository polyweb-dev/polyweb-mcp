import { providerTypeName } from "@/domains/providers"
import { Button } from "@/shared/ui/button"
import { FormActions } from "@/shared/ui/FormActions"
import { Modal } from "@/shared/ui/Modal"

/** Shown when a key or a project's limits saved but the balance-only connection could not be created. */
export function BalanceNotSaved({ provider, saved, onClose }: {
  provider: string
  /** What did save, as a clause: "The key is saved". */
  saved: string
  onClose: () => void
}) {
  const name = providerTypeName(provider)
  return <Modal isOpen onClose={onClose} title={`${name} balance not connected`} maxWidth="md">
    <p className="text-[13px] leading-5">{saved}, but the {name} balance connection did not save. You can connect it later.</p>
    <FormActions><Button type="button" size="form" autoFocus onClick={() => onClose()}>OK</Button></FormActions>
  </Modal>
}
