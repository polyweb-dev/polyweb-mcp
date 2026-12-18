import {
  USAGE_COLUMN_HINTS,
  USAGE_COLUMN_LABELS,
  usageAmount,
  usageAmountTitle,
  usageOperationLabel,
  usageTotalsView,
} from "@/domains/usage"
import type { ProjectUsageTotal, UsageAmountColumn, UsageAmounts } from "@/domains/usage"
import type { ProjectOrder } from "@/domains/routing"
import { EstimatedMark } from "@/shared/ui/EstimatedMark"
import { rankByMetric, shareOf, USAGE_METRIC_TONES, type UsageMetric } from "../model/usageDashboard"
import { usageProviderLabel } from "../model/usageView"
import { UsageProviderCell } from "./UsageProviderCell"
import { renderShareCell, renderUsageTable, type UsageColumn } from "./usageTableParts"

const FIXED_COLUMNS: UsageColumn[] = [
  { label: "Provider" },
  { label: "Operation" },
  { label: "Share" },
  { label: "Calls", numeric: true },
]

/** The amount a share bar compares; a row without that unit counts as none. */
const metricAmount = (amounts: UsageAmounts, metric: UsageMetric): number =>
  (metric === "cost" ? amounts.usd : metric === "calls" ? amounts.calls : amounts.credits) ?? 0

const FOOTER_CELL = "border-t border-[var(--border-subtle)] tnum text-right fs-cell-strong"

function amountCells(amounts: UsageAmounts, columns: readonly UsageAmountColumn[], className: string) {
  return columns.map((column) => {
    const { text, estimated } = usageAmount(amounts, column)
    return (
      <td
        key={column}
        className={text === "—" ? `${className} text-[var(--muted)]` : className}
        title={usageAmountTitle(amounts, column)}
      >
        {estimated && <EstimatedMark />}
        {text}
      </td>
    )
  })
}

/**
 * Calls and metered units per provider and operation, every unit kind in its
 * own column, ranked by and showing each row's share of the active metric,
 * with a total row when more than one provider row is listed.
 */
export function UsageTotalsTable({ totals, order, metric }: { totals: readonly ProjectUsageTotal[]; order?: ProjectOrder; metric: UsageMetric }) {
  const view = usageTotalsView(totals, order)
  const rows = rankByMetric(view.rows, (row) => metricAmount(row, metric), (row) => `${usageProviderLabel(row.provider)} ${usageOperationLabel(row.operation)}`)
  const total = metricAmount(view.total, metric)
  const columns: UsageColumn[] = [
    ...FIXED_COLUMNS,
    ...view.columns.map((column) => ({
      label: USAGE_COLUMN_LABELS[column],
      hint: USAGE_COLUMN_HINTS[column],
      numeric: true,
    })),
  ]
  const footer =
    view.rows.length > 1 ? (
      <tr>
        <td colSpan={3} className="border-t border-[var(--border-subtle)] fs-cell-strong">
          Total
        </td>
        <td className={FOOTER_CELL}>{view.total.calls.toLocaleString("en-US")}</td>
        {amountCells(view.total, view.columns, FOOTER_CELL)}
      </tr>
    ) : undefined
  return renderUsageTable({
    label: "Usage totals",
    columns,
    footer,
    rows: rows.map((row) => (
      <tr key={row.key}>
        <td>
          <UsageProviderCell provider={row.provider} />
        </td>
        <td>{usageOperationLabel(row.operation)}</td>
        {renderShareCell(shareOf(metricAmount(row, metric), total), USAGE_METRIC_TONES[metric])}
        <td className="tnum text-right">{row.calls.toLocaleString("en-US")}</td>
        {amountCells(row, view.columns, "tnum text-right")}
      </tr>
    )),
  })
}
