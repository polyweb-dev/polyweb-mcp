import type { ProviderAuthLimits } from "@/domains/dashboard"
import type { BackendManualQuota } from "@/domains/dashboard/api/manualQuotaWire"
import type { KeyBalance } from "./keyBalances"
import { subtractDecimal } from "./manualQuotaMath"
import type { BalancePrefill } from "./providerInfo"
import type { ManualQuotaDefaults } from "./useQuotaForm"
import type { ProviderCardView } from "./providerCardView"
import type { ProviderLimitsController } from "./useProviderLimits"
import { dashboardMinuteCeiling } from "./providerCardFunds"
import { nativeLeftText } from "./numberText"

export function manualDefaults(manual: BackendManualQuota | null): ManualQuotaDefaults | null {
  return manual === null ? null : { billingStart: manual.billing_start, billingEnd: manual.billing_end,
    allowance: manual.allowance, used: manual.current_usage }
}

export function rowBalance(view: ProviderCardView): string | null {
  const status = view.amountText ?? (view.fallback === null ? null : nativeLeftText(view.fallback.usd, "USD"))
  return status && view.auth.aggregate_pool?.manual_anchor ? status + " · manual balance" : status
}

export function hideRowRefresh(view: ProviderCardView, controller: ProviderLimitsController, hasKeys: boolean): boolean {
  return hasKeys || !view.refreshable || controller.refreshSkipped
}

export function keyBalancePrefill(key: KeyBalance, auth: ProviderAuthLimits): BalancePrefill | null {
  const remaining = key.balance?.remaining?.trim()
  const allowance = [key.balance?.allowance, auth.aggregate_pool?.allowance, auth.detail?.native_allowance].map((v) => v?.trim()).find(Boolean)
  return remaining && allowance && subtractDecimal(allowance, remaining) !== null ? { allowance, remaining } : null
}

export function confirmedRowCeiling(view: ProviderCardView, confirmed: { ceiling: string; providerId: string; authMode: string | null } | null, providerId: string): string | null {
  if (!view.rule.rateTier || !confirmed || confirmed.providerId !== providerId || confirmed.authMode !== view.auth.auth_mode) return null
  return dashboardMinuteCeiling(view.auth) !== confirmed.ceiling ? confirmed.ceiling : null
}
