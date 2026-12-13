import { providerTypeName } from "@/domains/providers"
import { Checkbox } from "@/shared/ui/Checkbox"

/** The optional OAuth connection that only reads a provider's account balance. */
export function BalanceOption({ provider, checked, onChange }: { provider: string; checked: boolean; onChange: (value: boolean) => void }) {
  return <div className="space-y-1">
    <Checkbox checked={checked} onChange={onChange} label={`Connect your ${providerTypeName(provider)} account to show the balance`} />
    <p className="text-sm text-[var(--muted)]">Calls use the API key. Without the connection, Polyweb still tracks spending against your budget but cannot show your remaining {providerTypeName(provider)} credit.</p>
  </div>
}
