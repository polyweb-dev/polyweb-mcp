import { providerTypeName } from "@/domains/providers"

/** The optional OAuth connection that only reads a provider's account balance. */
export function BalanceOption({ provider, checked, onChange }: { provider: string; checked: boolean; onChange: (value: boolean) => void }) {
  return <div className="space-y-1">
    <label className="flex items-center gap-2">
      <input type="checkbox" checked={checked} onChange={(event) => onChange(event.target.checked)} />
      Connect your {providerTypeName(provider)} account to show the balance
    </label>
    <p className="text-sm text-[var(--muted)]">Calls use the API key. Without the connection, Polyweb still tracks spending against your budget but cannot show your remaining {providerTypeName(provider)} credit</p>
  </div>
}
