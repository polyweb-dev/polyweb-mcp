import { useCallback, useEffect, useState } from "react"
import { usePolyweb } from "@/context/usePolyweb"
import { toBackendId } from "@/services/api/mappers"
import { apiService, type ManualQuotaScope } from "@/services/api/polywebApi"
import type {
  BackendManualQuota,
  BackendManualQuotaPayload,
} from "@/domains/dashboard/api/manualQuotaWire"
import { formatManualRange, formatPercent1dp, remainingPercent1dp } from "./manualQuotaMath"

export interface ManualQuotaEstimate {
  percentText: string
  rangeText: string
  percent: number
}

export interface ManualQuotaOverlay {
  manual: BackendManualQuota | null
  estimate: ManualQuotaEstimate | null
  save: (payload: BackendManualQuotaPayload) => Promise<void>
  remove: () => Promise<void>
}

function toEstimate(manual: BackendManualQuota | null): ManualQuotaEstimate | null {
  if (!manual) return null
  const percent = remainingPercent1dp(manual.allowance, manual.current_usage)
  if (percent === null) return null
  return {
    percentText: formatPercent1dp(percent) + "% remaining",
    rangeText: "Manual Entry " + formatManualRange(manual.billing_start, manual.billing_end),
    percent,
  }
}

/**
 * Manual billing-entry overlay state for one provider row. Reads stay honest:
 * an empty entry (200 null) or a failed read leaves `manual` null so no
 * estimated line is invented. Saves refresh the dashboard and then resolve.
 */
function scopeArg(credentialId?: string, poolId?: string): ManualQuotaScope | undefined {
  return poolId ? { poolId } : credentialId ? { credentialId } : undefined
}

export function useManualQuota(providerId: string, eligible: boolean, scope?: ManualQuotaScope): ManualQuotaOverlay {
  const { refreshDashboard } = usePolyweb()
  const { credentialId, poolId } = scope ?? {}
  const scopeKey = `${providerId}|${poolId ?? ""}|${credentialId ?? ""}`
  const [stored, setStored] = useState<{ key: string; entry: BackendManualQuota | null }>({ key: scopeKey, entry: null })
  const manual = stored.key === scopeKey ? stored.entry : null

  useEffect(() => {
    if (!eligible) return
    let cancelled = false
    apiService
      .getManualQuota(toBackendId(providerId), scopeArg(credentialId, poolId))
      .then((entry) => {
        if (!cancelled) setStored({ key: scopeKey, entry })
      })
      .catch(() => {
        // No invented overlay: a failed read leaves the row as-is.
      })
    return () => {
      cancelled = true
    }
  }, [eligible, providerId, credentialId, poolId, scopeKey])

  const save = useCallback(
    async (payload: BackendManualQuotaPayload): Promise<void> => {
      const saved = await apiService.putManualQuota(toBackendId(providerId), payload, scopeArg(credentialId, poolId))
      setStored({ key: scopeKey, entry: saved })
      await refreshDashboard()
    },
    [providerId, credentialId, poolId, scopeKey, refreshDashboard]
  )

  const remove = useCallback(async (): Promise<void> => {
    await deleteManualQuota(providerId, scopeArg(credentialId, poolId))
    setStored({ key: scopeKey, entry: null })
    await refreshDashboard()
  }, [providerId, credentialId, poolId, scopeKey, refreshDashboard])

  return { manual, estimate: toEstimate(manual), save, remove }
}

/**
 * Save one manual entry for any provider through the one manual-quota path.
 *
 * The balance modal retargets its provider, so the same PUT route serves every
 * target. The payload stays unchanged.
 */
export async function saveManualQuotaFor(
  providerId: string,
  payload: BackendManualQuotaPayload,
  scope?: ManualQuotaScope
): Promise<void> {
  await apiService.putManualQuota(toBackendId(providerId), payload, scope)
}

export async function deleteManualQuota(providerId: string, scope?: ManualQuotaScope): Promise<void> {
  await apiService.deleteManualQuota(toBackendId(providerId), scope)
}
