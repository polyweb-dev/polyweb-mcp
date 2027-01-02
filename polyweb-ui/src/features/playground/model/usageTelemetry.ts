import type { FetchResponse, SearchResponse } from "@/domains/execution"
import { formatCallCost, formatCostTotal, providerCallCost } from "@/domains/providers"
import type { ProviderPrice } from "@/domains/providers"

/** One telemetry item of the results bar: a label and its value with a unit. */
export interface UsageTelemetry {
  label: string
  value: string
}

type TelemetrySubject = Pick<
  SearchResponse | FetchResponse,
  "costUnitKind" | "costEstimateCredits" | "costUsd" | "costSource" | "pendingMetering"
>

function formatEstimatedUsd(usd: number, estimated: boolean): string {
  if (usd === 0) return "$0.00"
  const formatted = formatCostTotal(usd)
  const match = /^(\$[\d,]+)\.(\d+)$/.exec(formatted)
  const padded = match ? `${match[1]}.${match[2]!.padEnd(4, "0")}` : formatted
  return estimated ? `~${padded}` : padded
}

function creditWithUsd(response: TelemetrySubject): string | null {
  if (response.costUnitKind !== "CREDIT" || response.costUsd === undefined || response.costUsd === null) {
    return null
  }
  const credits = response.costEstimateCredits
  const creditText = `${credits.toLocaleString("en-US", { maximumFractionDigits: 4 })} ${credits === 1 ? "credit" : "credits"}`
  const usdText = formatEstimatedUsd(response.costUsd, response.costSource === "estimated")
  return `${creditText} (${usdText})`
}

/**
 * Format per-call charge for Search and Fetch telemetry.
 * Prefers pending-metering status, recorded USD + native credit count (cleanly
 * showing 0 credits vs N credits), or recorded dollars / catalog prices.
 */
export function usageTelemetry(
  response: TelemetrySubject,
  price?: ProviderPrice,
  operation: "search" | "fetch" = "search",
): UsageTelemetry {
  if (response.pendingMetering) return { label: "Cost", value: "Pending metering" }
  const unitKind = response.costUnitKind
  if (unitKind === "FREE" || unitKind === "USD") {
    return { label: "Cost", value: formatCallCost(unitKind === "FREE" ? 0 : response.costEstimateCredits) }
  }
  const creditLine = creditWithUsd(response)
  if (creditLine !== null) return { label: "Cost", value: creditLine }
  return { label: "Cost", value: price?.free ? formatCallCost(0) : providerCallCost(price, operation) }
}
