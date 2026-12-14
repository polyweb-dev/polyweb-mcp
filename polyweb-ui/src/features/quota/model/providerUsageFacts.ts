import type { ProviderAuthLimits } from "@/domains/dashboard"
import type { BackendManualQuota } from "@/domains/dashboard/api/manualQuotaWire"
import type { KeyBalance } from "./keyBalances"
import { subtractDecimal } from "./manualQuotaMath"
import type { BalancePrefill } from "./providerInfo"
import type { ManualQuotaDefaults } from "./useQuotaForm"
import type { ProviderCardView } from "./providerCardView"
import type { ProviderLimitsController } from "./useProviderLimits"
import { dashboardMinuteCeiling } from "./providerCardFunds"

export function manualDefaults(manual: BackendManualQuota | null): ManualQuotaDefaults | null {
  return manual === null ? null : { billingStart: manual.billing_start, billingEnd: manual.billing_end,
    allowance: manual.allowance, used: manual.current_usage }
}

export function hideRowRefresh(view: ProviderCardView, controller: ProviderLimitsController, hasKeys: boolean): boolean {
  return hasKeys || !view.refreshable || controller.refreshSkipped
}

export function keyBalancePrefill(key: KeyBalance): BalancePrefill | null {
  const remaining = key.balance?.remaining?.trim()
  const allowance = key.balance?.allowance?.trim()
  return remaining && allowance && subtractDecimal(allowance, remaining) !== null ? { allowance, remaining } : null
}

export function confirmedRowCeiling(rateTier: boolean, auth: ProviderAuthLimits, confirmed: { ceiling: string; providerId: string; authMode: string | null } | null, providerId: string): string | null {
  if (!rateTier || !confirmed || confirmed.providerId !== providerId || confirmed.authMode !== auth.auth_mode) return null
  return dashboardMinuteCeiling(auth) !== confirmed.ceiling ? confirmed.ceiling : null
}
