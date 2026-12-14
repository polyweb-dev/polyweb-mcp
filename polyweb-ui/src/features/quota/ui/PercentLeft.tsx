import type { ReactNode } from "react"
import { percentLabel, percentTone, type PercentTone } from "../model/balanceFigure"

const TONE: Record<PercentTone, string> = {
  healthy: "text-[var(--status-healthy)]",
  warning: "text-[var(--status-warning)]",
  danger: "text-[var(--status-danger)]",
}

/** The remaining share of one rate window as one status-toned figure. */
export function PercentLeft({ percent }: { percent: number }): ReactNode {
  return <span className={"tnum font-medium " + TONE[percentTone(percent)]}>{percentLabel(percent)}</span>
}
