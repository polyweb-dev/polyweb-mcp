import { providerTypeName } from "@/domains/providers"
import { ConfirmDialog } from "@/shared/ui/ConfirmDialog"

/** Shown when the pool or key saved but its balance-only connection could not be created. */
export function BalanceNotSaved({ provider, saved, onClose }: {
  provider: string
  /** What did save, e.g. "The pool" or "The key". */
  saved: string
  onClose: () => void
}) {
  const name = providerTypeName(provider)
  return <ConfirmDialog open tone="default" pending={false} confirmLabel="OK" onConfirm={onClose} onClose={onClose}
    title={`${name} balance not connected`}
    message={`${saved} is saved, but the ${name} balance connection did not save. You can connect it later.`} />
}
