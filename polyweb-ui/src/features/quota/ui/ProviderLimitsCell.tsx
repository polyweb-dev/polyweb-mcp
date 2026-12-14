import type { ReactNode } from "react"
import type { ProviderAuthLimits, RateBarView, UsdConfidence } from "@/domains/dashboard"
import { formatDateTime } from "@/shared/lib/formatTime"
import { RemainingBar } from "@/shared/ui/RemainingBar"
import { groupDigits } from "../model/numberText"
import type { ProviderCardView } from "../model/providerCardView"
import { compactRateCeilings } from "../model/providerRateFacts"
import { rateBarRows } from "../model/rateBarRows"
import { operationAvailable } from "../model/usdCardModel"
import { callsText, formatQuotaCount } from "../model/usdDisplay"

export interface ProviderLimitsCellProps {
  providerId: string; providerName: string; view: ProviderCardView; auth?: ProviderAuthLimits; confirmedCeiling?: string | null; rateTierSlot?: ReactNode
}

const WIN = { "1h": ["hourly", "/hr", "hour"], "1d": ["daily", "/day", "day"] } as const
const UNIT = { requests: ["req", "requests"], urls: ["URLs", "URLs"] } as const
const CONF: Partial<Record<UsdConfidence, string>> = { observed: "Observed", estimated: "Estimated" }

function barCount(bar: RateBarView, whole: boolean): string | null {
  const fmt = whole && bar.unit === "requests" ? callsText : formatQuotaCount
  const [rem, lim] = [bar.remaining === null ? null : fmt(bar.remaining), bar.limit === null ? null : fmt(bar.limit)]
  return rem && lim && Number(bar.limit) > 0 ? `${groupDigits(rem)}/${groupDigits(lim)} ${UNIT[bar.unit][0]}${WIN[bar.window][1]} left` : null
}

function barRow(bar: RateBarView, providerName: string, opt: { title: string | null; whole: boolean; splitWin: boolean }): ReactNode {
  const count = barCount(bar, opt.whole)
  const base = bar.operation === "search" ? "Search" : "Fetch"
  const label = opt.title ?? (opt.splitWin ? `${base} · ${WIN[bar.window][2]}` : base)
  const aria = opt.title === null ? `${providerName} ${bar.operation} ${WIN[bar.window][0]} ${UNIT[bar.unit][1]} remaining` : `${providerName} search and fetch limits remaining`
  const notes = [CONF[bar.confidence], bar.resetAt === null ? null : `Resets ${formatDateTime(bar.resetAt)}`].filter(Boolean) as string[]
  return (
    <div key={`${bar.bucketId}-${bar.window}-${bar.operation}`} className="space-y-1" title={notes.length ? notes.join(" · ") : undefined}>
      <div className="tnum flex flex-wrap items-baseline justify-between gap-x-2 text-[11px] xl:text-[12px] leading-tight"><span className="font-medium whitespace-nowrap text-[var(--text-strong)]">{label}</span>{count && <span aria-hidden="true" className="whitespace-nowrap text-[var(--text)]">{count}</span>}</div>
      <RemainingBar percentRemaining={bar.percentRemaining} label={aria} {...(count ? { valueText: count } : {})} />
      {notes.length > 0 && <div className="flex flex-wrap gap-x-2 text-[11px] leading-tight text-[var(--muted)]">{notes.map((p) => <span key={p}>{p}</span>)}</div>}
    </div>
  )
}

export function ProviderLimitsCell({ providerId, providerName, view, auth: authOverride, confirmedCeiling, rateTierSlot }: ProviderLimitsCellProps): ReactNode {
  const auth = authOverride ?? view.auth
  const fetchAvailable = auth === view.auth ? view.fetchAvailable : operationAvailable(auth, "fetch")
  const barRows = view.rule.noRateBars ? [] : rateBarRows(auth.rate_progress, fetchAvailable, view.rule.sharedRateBars)
  if (barRows.length > 0) return <div className="min-w-[126px] xl:min-w-[168px] space-y-1.5">{barRows.map(({ bar }) => barRow(bar, providerName, { title: view.rule.sharedRateTitle, whole: view.rule.sharedRateBars, splitWin: barRows.some((o) => o.bar.operation === bar.operation && o.bar.window !== bar.window) }))}{rateTierSlot}</div>
  const ceilings = compactRateCeilings(auth, providerId, view.rule.wholeRequests, confirmedCeiling ?? undefined)
  if (ceilings.length === 0 && !rateTierSlot) return <span className="text-[var(--muted)]">—</span>
  return <div className="space-y-1.5">{ceilings.length > 0 && <div className="tnum flex flex-col max-md:items-end gap-0.5 text-[11px] xl:text-[12px] leading-tight text-[var(--text)]">{ceilings.map((c) => <span key={c} className="whitespace-nowrap">{c}</span>)}</div>}{rateTierSlot}</div>
}
