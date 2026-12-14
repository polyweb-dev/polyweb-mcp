import type { ReactNode } from "react"
import type { BalanceFigure } from "../model/balanceFigure"

/** "$37.50 / $50.00", "997 / 1,000 credits", or "$37.50 left" without a total. */
export function FigureLine({ figure }: { figure: BalanceFigure }): ReactNode {
  return (
    <span className="tnum whitespace-nowrap text-[var(--text-strong)]">
      {figure.amount}
      {figure.total !== null && <span className="text-[var(--muted)]"> / {figure.total}</span>}
      {figure.unit !== null && <span className="text-[var(--muted)]"> {figure.unit}</span>}
      {figure.total === null && figure.phrased !== true && <span className="text-[var(--muted)]"> left</span>}
    </span>
  )
}
