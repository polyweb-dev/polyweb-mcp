import type { ReactNode } from "react"
import type { ProviderAuthLimits, RateBarView, UsdConfidence } from "@/domains/dashboard"
import { formatDateTime } from "@/shared/lib/formatTime"
import { creditLimitLines, grantCaps } from "../model/creditLimit"
import type { KeyBalance } from "../model/keyBalances"
import { groupDigits } from "../model/numberText"
import type { ProviderCardView } from "../model/providerCardView"
import { rateBarRows } from "../model/rateBarRows"
import { operationAvailable } from "../model/usdCardModel"
import { callsText, formatQuotaCount } from "../model/usdDisplay"
import { PercentLeft } from "./PercentLeft"

export interface CreditLimitCellProps {
  providerName: string; view: ProviderCardView; auth: ProviderAuthLimits; keyBalance: KeyBalance | null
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

function railBarRows(view: ProviderCardView, auth: ProviderAuthLimits, keyBalance: KeyBalance | null) {
  if (view.rule.noRateBars || (keyBalance?.authMode === "keyless" && auth.auth_mode !== "keyless")) return []
  const fetchAvailable = auth === view.auth ? view.fetchAvailable : operationAvailable(auth, "fetch")
  return rateBarRows(auth.rate_progress, fetchAvailable, view.rule.sharedRateBars)
}

/**
 * The Credit / Balance limit cell: the hour and day quota rows of a rail
 * (Tinyfish's three rows, Keenable keyless), else its credit, dollar and
 * grant caps; operator grants follow the quota rows too. Rate ceilings stay
 * in the Rate limits cell.
 */
export function CreditLimitCell({ providerName, view, auth, keyBalance }: CreditLimitCellProps): ReactNode {
  const barRows = railBarRows(view, auth, keyBalance)
  const lines = barRows.length > 0 ? grantCaps(auth) : creditLimitLines(view, auth, keyBalance)
  const caps = lines.length === 0 ? null : <div data-credit-limits className="tnum flex flex-col max-md:items-end gap-0.5 text-[11px] xl:text-[12px] leading-tight text-[var(--text)]">{lines.map((line) => <span key={line} className="xl:whitespace-nowrap">{line}</span>)}</div>
  if (barRows.length === 0) return caps ?? <span className="text-[var(--muted)]">Not published</span>
  const rows = <div data-quota-rows className="tnum inline-grid grid-cols-[auto_auto] gap-x-1.5 xl:gap-x-3 gap-y-0.5 text-[11px] leading-tight xl:text-[12px] max-md:ml-auto">{barRows.map(({ bar }) => barRow(bar, providerName, { title: view.rule.sharedRateTitle, whole: view.rule.sharedRateBars }))}</div>
  return caps === null ? rows : <div className="flex flex-col items-start gap-1 max-md:items-end">{rows}{caps}</div>
}
