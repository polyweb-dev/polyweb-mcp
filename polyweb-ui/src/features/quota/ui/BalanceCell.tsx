import type { ReactNode } from "react"
import { formatDateTime, formatRelativeTime } from "@/shared/lib/formatTime"
import { Tag } from "@/shared/ui/Tag"
import type { BalanceFigure } from "../model/balanceFigure"
import { FigureLine } from "./FigureLine"

export interface BalanceCellProps {
  figure: BalanceFigure | null
  /** The quiet state shown without a figure: "Not set", "Free tier", "Not synced". */
  status: string | null
  /** The vendor refused for lack of funds (HTTP 402) or confirmed zero prepaid credits. */
  out?: boolean
  /** The last vendor balance reading could not be refreshed and may be outdated. */
  stale?: boolean
  /** Shared team name when this balance covers multiple team keys. */
  teamLabel?: string | null
  /** Short caption parts; the relative time follows them. */
  caption?: (string | null)[]
  /** Hover facts that stay out of the cell: source, USD value, notes. */
  details?: (string | null | undefined)[]
  observedAt: string | null
  now: number
}

const joined = (parts: (string | null | undefined)[], separator: string): string =>
  parts.filter((part): part is string => typeof part === "string" && part !== "").join(separator)

function relativeTime(observedAt: string | null, now: number): string | null {
  const at = observedAt === null ? NaN : Date.parse(observedAt)
  return Number.isFinite(at) ? formatRelativeTime(at, now) : null
}

function cellHead(figure: BalanceFigure | null, status: string | null, out: boolean, stale: boolean): ReactNode {
  const primary = out
    ? <span className="whitespace-nowrap font-medium text-[var(--status-danger)]">Out of credits</span>
    : figure !== null
      ? <FigureLine figure={figure} />
      : <span className="whitespace-nowrap text-[var(--muted)]">{status}</span>
  if (!stale) return primary
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5">
      {primary}
      <Tag tone="warning">Stale</Tag>
    </span>
  )
}

function balanceCaption(teamLabel: string | null, caption: (string | null)[], observedAt: string | null, now: number): string {
  return joined([teamLabel ? `${teamLabel} (shared)` : null, ...caption, relativeTime(observedAt, now)], " · ")
}

function balanceTitle(details: (string | null | undefined)[], stale: boolean, observedAt: string | null): string {
  return joined([
    ...details,
    stale ? "The last provider reading is out of date" : null,
    observedAt === null ? null : formatDateTime(observedAt),
  ], "\n")
}

/**
 * One Balance cell: the figure or a quiet state on one line, then one short
 * caption with the freshness. The source, the USD value, the provider notes,
 * and the exact time sit in the hover text. No bar.
 */
export function BalanceCell({
  figure,
  status,
  out = false,
  stale = false,
  teamLabel = null,
  caption = [],
  details = [],
  observedAt,
  now,
}: BalanceCellProps): ReactNode {
  const text = balanceCaption(teamLabel, caption, observedAt, now)
  const title = balanceTitle(details, stale, observedAt)
  return (
    <span className="inline-flex flex-col leading-tight max-md:items-end" {...(title === "" ? {} : { title })}>
      {cellHead(figure, status, out, stale)}
      {text !== "" && (
        <span className={`${teamLabel === null ? "whitespace-nowrap " : ""}text-[11px] leading-4 text-[var(--muted)]`}>
          {text}
        </span>
      )}
    </span>
  )
}
