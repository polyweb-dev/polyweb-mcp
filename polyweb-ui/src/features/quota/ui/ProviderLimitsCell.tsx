import type { ReactNode } from "react"
import type { ProviderAuthLimits } from "@/domains/dashboard"
import type { ProviderCardView } from "../model/providerCardView"
import { compactRateCeilings } from "../model/providerRateFacts"

export interface ProviderLimitsCellProps {
  providerId: string; view: ProviderCardView; auth?: ProviderAuthLimits; confirmedCeiling?: string | null; rateTierSlot?: ReactNode
}

/**
 * The Rate limits cell: the per-second and per-minute ceilings of a rail and
 * the Tavily tier control. Hour and day quotas live in the Credit / Balance
 * limit cell.
 */
export function ProviderLimitsCell({ providerId, view, auth: authOverride, confirmedCeiling, rateTierSlot }: ProviderLimitsCellProps): ReactNode {
  const auth = authOverride ?? view.auth
  const ceilings = compactRateCeilings(auth, providerId, view.rule.wholeRequests, confirmedCeiling ?? undefined)
  if (ceilings.length === 0 && !rateTierSlot) return <span className="text-[var(--muted)]">Not published</span>
  return <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 max-md:justify-end xl:flex-nowrap xl:gap-x-3">{ceilings.length > 0 && <div className="tnum flex flex-col max-md:items-end gap-0.5 text-[11px] xl:text-[12px] leading-tight text-[var(--text)]">{ceilings.map((c) => <span key={c} className="whitespace-nowrap">{c}</span>)}</div>}{rateTierSlot}</div>
}
