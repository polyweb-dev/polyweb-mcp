import type { ReactNode } from "react"
import { formatDateTime, formatRelativeTime } from "@/shared/lib/formatTime"
import type { BalanceFigure } from "../model/balanceFigure"
import { FigureLine } from "./FigureLine"

export interface BalanceCellProps {
  figure: BalanceFigure | null
  /** The quiet state shown without a figure: "Not set", "Free tier". */
  status: string | null
  /** The vendor refused for lack of funds (HTTP 402). */
  out?: boolean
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

function cellHead(figure: BalanceFigure | null, status: string | null, out: boolean): ReactNode {
  if (out) return <span className="whitespace-nowrap font-medium text-[var(--status-danger)]">Out of credits</span>
  if (figure !== null) return <FigureLine figure={figure} />
  return <span className="whitespace-nowrap text-[var(--muted)]">{status}</span>
}

/**
 * One Balance cell: the figure or a quiet state on one line, then one short
 * caption with the freshness. The source, the USD value, the provider notes,
 * and the exact time sit in the hover text. No bar.
 */
export function BalanceCell({ figure, status, out = false, caption = [], details = [], observedAt, now }: BalanceCellProps): ReactNode {
  const text = joined([...caption, relativeTime(observedAt, now)], " · ")
  const title = joined([...details, observedAt === null ? null : formatDateTime(observedAt)], "\n")
  return (
    <span className="inline-flex flex-col leading-tight max-md:items-end" {...(title === "" ? {} : { title })}>
      {cellHead(figure, status, out)}
      {text !== "" && <span className="whitespace-nowrap text-[11px] leading-4 text-[var(--muted)]">{text}</span>}
    </span>
  )
}
