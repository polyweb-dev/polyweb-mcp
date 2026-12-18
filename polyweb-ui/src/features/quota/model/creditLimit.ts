import type { ProviderAuthLimits } from "@/domains/dashboard"
import { formatCostTotal } from "@/domains/providers"
import { nativeFigure } from "./balanceFigure"
import type { KeyBalance } from "./keyBalances"
import { isPositiveDecimal } from "./manualQuotaMath"
import type { ProviderCardView } from "./providerCardView"

/** "1,000 credits" or "$50.00": one allowance formatted in its own unit, never compared with a remaining amount. */
function allowanceText(allowance: string, unit: string): string | null {
  if (!isPositiveDecimal(allowance)) return null
  const { total, unit: label } = nativeFigure(allowance, allowance, unit, null)
  return total === null ? null : label === null ? total : `${total} ${label}`
}

/** The allowance a rail states for itself: the active rail's native credits, else its aggregate pool. */
function railAllowance(view: ProviderCardView, auth: ProviderAuthLimits): string | null {
  const credits = auth === view.auth ? view.nativeDisplay?.credits : undefined
  if (credits?.allowance != null) return allowanceText(credits.allowance, "CREDIT")
  const pool = auth.aggregate_pool
  return pool?.allowance == null ? null : allowanceText(pool.allowance, pool.native_unit)
}

/** The allowance of one key's own balance, else of its rail, else the active rail's dollar allowance. */
function allowanceCap(view: ProviderCardView, auth: ProviderAuthLimits, key: KeyBalance | null): string | null {
  const own = key?.balance
  if (own?.allowance != null) return allowanceText(own.allowance, own.unit)
  const rail = railAllowance(view, auth)
  if (rail !== null || auth !== view.auth) return rail
  return view.model.allowanceUsd === null ? null : allowanceText(view.model.allowanceUsd, "USD")
}

/** Operator-granted spend caps per operation: "Search grant $5.00/month". */
export function grantCaps(auth: ProviderAuthLimits): string[] {
  const grants = auth.grants
  if (auth.auth_mode === "keyless" || grants === null) return []
  return ([["Search", grants.search_granted_usd], ["Fetch", grants.fetch_granted_usd]] as const)
    .filter(([, granted]) => isPositiveDecimal(granted))
    .map(([label, granted]) => `${label} grant ${formatCostTotal(granted)}/${grants.period}`)
}

/**
 * The credit, dollar and grant caps of one Key balances row, never a rate
 * ceiling. A keyless rail has no credit allowance, so it states none. The
 * grants are the only operator cap: a remaining grant is not a second limit.
 */
export function creditLimitLines(view: ProviderCardView, auth: ProviderAuthLimits, key: KeyBalance | null): string[] {
  if (auth.auth_mode === "keyless" || key?.authMode === "keyless") return []
  const allowance = allowanceCap(view, auth, key)
  return allowance === null ? grantCaps(auth) : [allowance, ...grantCaps(auth)]
}
