import type { ReactNode } from "react"
import type { ProviderAuthLimits, RateBarView, UsdConfidence } from "@/domains/dashboard"
import { formatDateTime } from "@/shared/lib/formatTime"
import { groupDigits } from "../model/numberText"
import type { ProviderCardView } from "../model/providerCardView"
import { compactRateCeilings } from "../model/providerRateFacts"
import { rateBarRows } from "../model/rateBarRows"
import { operationAvailable } from "../model/usdCardModel"
import { PercentLeft } from "./PercentLeft"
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

function barRow(bar: RateBarView, providerName: string, opt: { title: string | null; whole: boolean }): ReactNode {
  const count = barCount(bar, opt.whole)
  const label = `${opt.title ?? (bar.operation === "search" ? "Search" : "Fetch")} · ${WIN[bar.window][2]}`
  const name = opt.title === null ? `${providerName} ${bar.operation} ${WIN[bar.window][0]} ${UNIT[bar.unit][1]} remaining` : `${providerName} search and fetch limits remaining`
  const facts = [count ?? "Limit not reported", CONF[bar.confidence], bar.resetAt === null ? null : `Resets ${formatDateTime(bar.resetAt)}`].filter(Boolean).join(" · ")
  return (
    <div key={`${bar.bucketId}-${bar.window}-${bar.operation}`} role="group" aria-label={`${name}: ${facts}`} title={facts} className="col-span-2 grid grid-cols-subgrid items-baseline">
      <span className="whitespace-nowrap text-[var(--text)]">{label}</span>
      <span className="text-right">{bar.percentRemaining === null ? <span className="text-[var(--muted)]">—</span> : <PercentLeft percent={bar.percentRemaining} />}</span>
    </div>
  )
}

export function ProviderLimitsCell({ providerId, providerName, view, auth: authOverride, confirmedCeiling, rateTierSlot }: ProviderLimitsCellProps): ReactNode {
  const auth = authOverride ?? view.auth
  const fetchAvailable = auth === view.auth ? view.fetchAvailable : operationAvailable(auth, "fetch")
  const barRows = view.rule.noRateBars ? [] : rateBarRows(auth.rate_progress, fetchAvailable, view.rule.sharedRateBars)
  if (barRows.length > 0) return <div data-rate-rows className="tnum inline-grid grid-cols-[auto_auto] gap-x-3 gap-y-0.5 text-[11px] leading-tight xl:text-[12px] max-md:ml-auto">{barRows.map(({ bar }) => barRow(bar, providerName, { title: view.rule.sharedRateTitle, whole: view.rule.sharedRateBars }))}</div>
  const ceilings = compactRateCeilings(auth, providerId, view.rule.wholeRequests, confirmedCeiling ?? undefined)
  if (ceilings.length === 0 && !rateTierSlot) return <span className="text-[var(--muted)]">Not published</span>
  return <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 max-md:justify-end xl:flex-nowrap xl:gap-x-3">{ceilings.length > 0 && <div className="tnum flex flex-col max-md:items-end gap-0.5 text-[11px] xl:text-[12px] leading-tight text-[var(--text)]">{ceilings.map((c) => <span key={c} className="whitespace-nowrap">{c}</span>)}</div>}{rateTierSlot}</div>
}
