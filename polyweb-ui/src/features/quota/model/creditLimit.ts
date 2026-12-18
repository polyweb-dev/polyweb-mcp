import type { ProviderAuthLimits } from "@/domains/dashboard"
import { formatCostTotal } from "@/domains/providers"
import { nativeFigure, providerBalance, shownBalance } from "./balanceFigure"
import type { KeyBalance } from "./keyBalances"
import type { ProviderCardView } from "./providerCardView"

/** "1,000 credits" or "$50.00": the total of one figure, or null without one. */
function capText(total: string | null, unit: string | null): string | null {
  return total === null ? null : unit === null ? total : `${total} ${unit}`
}

/** The allowance of one key's own balance, else of the provider-wide balance. */
function allowanceCap(view: ProviderCardView, key: KeyBalance | null): string | null {
  const own = key?.balance
  if (own?.allowance != null) {
    const figure = nativeFigure(own.allowance, own.allowance, own.unit, null)
    return capText(figure.total, figure.unit)
  }
  const { figure } = shownBalance(providerBalance(view))
  return figure === null ? null : capText(figure.total, figure.unit)
}

/** Granted spend caps per operation: "Search grant $5.00/month". */
function grantCaps(auth: ProviderAuthLimits): string[] {
  const grants = auth.grants
  if (grants === null) return []
  return ([["Search", grants.search_granted_usd], ["Fetch", grants.fetch_granted_usd]] as const)
    .filter(([, granted]) => Number(granted) > 0)
    .map(([label, granted]) => `${label} grant ${formatCostTotal(granted)}/${grants.period}`)
}

/**
 * The credit, dollar and grant caps of one Key balances row, never a rate
 * ceiling. A keyless rail has no credit allowance, so it states none.
 */
export function creditLimitLines(view: ProviderCardView, auth: ProviderAuthLimits, key: KeyBalance | null): string[] {
  if (auth.auth_mode === "keyless") return []
  const localCap = view.nativeDisplay?.credits?.localCap
  return [
    allowanceCap(view, key),
    localCap == null ? null : `Budget limit ${formatCostTotal(localCap)}`,
    ...grantCaps(auth),
  ].filter((line): line is string => line !== null)
}
