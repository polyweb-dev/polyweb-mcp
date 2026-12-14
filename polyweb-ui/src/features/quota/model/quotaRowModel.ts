import type { ProviderConfig } from "@/domains/providers"
import { isMissingQuotaSnapshot } from "@/domains/dashboard"
import type { DashboardQuota } from "@/domains/dashboard"
import { isManualQuotaEligible, MANUAL_ENTRY_PROVIDERS } from "./quotaEligibility"
import { resolveQuota } from "./quotaDetails"
import type { ManualQuotaEstimate } from "./useManualQuota"

export interface QuotaRowEstimates {
  hasUsableEstimate: boolean
  pairedSnapshot: boolean
}

/**
 * Providers that may hold a manual native anchor under the current dashboard
 * snapshot. Exa keeps its USD correction action because its standard API key
 * exposes a local estimate, and Serper keeps its manual credit anchor action
 * because it has no vendor balance API, while other providers keep their
 * budget rule.
 */
export function manualEligibleProviders(
  providers: ProviderConfig[],
  dashboardQuotas: DashboardQuota[],
  manualQuotaEligible: typeof isManualQuotaEligible
): Set<string> {
  const ids = new Set<string>()
  for (const provider of providers) {
    const latest = dashboardQuotas.find((quota) => quota.provider === provider.id)
    const { display } = resolveQuota(provider, latest)
    const budgetNotConfigured =
      provider.id === "exa" ||
      provider.id === "serper" ||
      provider.id === "keenable" ||
      manualBudgetMissing(provider, latest, display.remainingPercent)
    if (manualQuotaEligible(provider.id, budgetNotConfigured)) ids.add(provider.id)
  }
  return ids
}

/**
 * Whether one provider lacks a vendor budget. A provider whose vendor reports a
 * snapshot or a comparable percentage needs no manual anchor. A missing
 * snapshot with no comparable percentage means the row can only offer Manual
 * Entry.
 */
export function manualBudgetMissing(
  provider: ProviderConfig,
  latestQuota: DashboardQuota | undefined,
  remainingPercent: number | null
): boolean {
  const noSnapshot = isMissingQuotaSnapshot(latestQuota)
  return (
    MANUAL_ENTRY_PROVIDERS.includes(provider.id) &&
    noSnapshot &&
    remainingPercent === null
  )
}

/**
 * Whether the snapshot alone is pairing evidence for one provider.
 *
 * An AUTHORITATIVE remaining-only snapshot proves a pair even while the status
 * endpoint is unreachable, so Disconnect stays available.
 */
export function pairedSnapshotOf(
  providerId: string,
  latestQuota: DashboardQuota | undefined
): boolean {
  return (
    providerId === "parallel" &&
    latestQuota?.source === "authoritative" &&
    latestQuota.remaining !== null
  )
}

/**
 * Row-level pairing decisions. A usable estimate — vendor percent, manual
 * window, or reported balance — means there is nothing to connect. An
 * AUTHORITATIVE remaining-only snapshot is itself pairing evidence, so
 * Disconnect stays available even when the status endpoint is unreachable.
 */
export function resolveQuotaRow(
  provider: ProviderConfig,
  latestQuota: DashboardQuota | undefined,
  remainingPercent: number | null,
  manualEstimate: ManualQuotaEstimate | null
): QuotaRowEstimates {
  const vendorBalance = latestQuota !== undefined && latestQuota.remaining !== null
  return {
    hasUsableEstimate:
      remainingPercent !== null || manualEstimate !== null || vendorBalance,
    pairedSnapshot: pairedSnapshotOf(provider.id, latestQuota),
  }
}
