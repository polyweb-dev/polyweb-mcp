/**
 * Bar-free balance figures of the Key balances table: dollars for USD
 * balances, counts for credits and requests, and the estimated USD value of a
 * credit balance for the hover text. Percent tones serve the rate windows. A
 * figure is never invented: unknown parts stay null.
 */
import type { UsdConversionProfile } from "@/domains/dashboard"
import { formatCostTotal } from "@/domains/providers"
import { balanceStatement } from "./balanceStatement"
import type { KeyBalance } from "./keyBalances"
import { groupDigits, nativeUnitLabel } from "./numberText"
import { ABOVE_ALLOWANCE_NOTE, type ProviderCardView } from "./providerCardView"
import { MANUAL_ENTRY_PROVIDERS } from "./quotaEligibility"
import { DEFAULT_TAVILY_PROFILE, formatCreditValue, profileOf, tavilyCreditsToUsd } from "./tavilyCredits"

const FREE_TIER = "Free tier"

export type PercentTone = "healthy" | "warning" | "danger"

/** The bands of the retired bars: above 75 healthy, 25 through 75 warning, below 25 danger. */
export function percentTone(percent: number): PercentTone {
  if (percent > 75) return "healthy"
  return percent >= 25 ? "warning" : "danger"
}

/** One decimal digit at most, and no trailing ".0". */
export function percentLabel(percent: number): string {
  return (percent % 1 === 0 ? percent.toFixed(0) : percent.toFixed(1)) + "%"
}

export interface BalanceFigure {
  amount: string
  total: string | null
  unit: string | null
  /** The amount already reads as a remaining amount ("$192.33 left"), so no "left" is added. */
  phrased?: boolean
  /** The estimated USD value of a credit balance: "≈ $7.98 value". */
  usd: string | null
}

export type ProviderBalance = { figure: BalanceFigure } | { status: string } | null

const count = (amount: string): string => groupDigits(formatCreditValue(amount) ?? amount)
const figureOf = (amount: string, phrased = false): BalanceFigure => ({ amount, total: null, unit: null, phrased, usd: null })

function usdValue(credits: string, profile: UsdConversionProfile | null): string | null {
  // An unpriced profile converts to null, which must never read as $0.00.
  const raw = profile === null ? null : tavilyCreditsToUsd(credits, profile)
  const value = raw === null ? NaN : Number(raw)
  return Number.isFinite(value) ? "≈ " + value.toLocaleString("en-US", { style: "currency", currency: "USD" }) + " value" : null
}

/** The price profile that values one provider's credits; Tavily falls back to its documented price. */
export function creditProfile(view: ProviderCardView): UsdConversionProfile | null {
  return view.nativeDisplay === null ? profileOf(view.auth) : (view.nativeDisplay.profile ?? DEFAULT_TAVILY_PROFILE)
}

/** Credits above the plan allowance, so a fraction would read above its own total. */
function aboveAllowance(remaining: string, allowance: string | null): boolean {
  return allowance !== null && Number(remaining) > Number(allowance)
}

/** One native amount with its total: USD as dollars, credits and requests as counts. A total below the amount is dropped. */
export function nativeFigure(remaining: string, rawAllowance: string | null, unit: string, profile: UsdConversionProfile | null): BalanceFigure {
  const allowance = aboveAllowance(remaining, rawAllowance) ? null : rawAllowance
  if (unit.trim().toUpperCase() === "USD") {
    return { amount: formatCostTotal(remaining), total: allowance === null ? null : formatCostTotal(allowance), unit: null, usd: null }
  }
  const credits = ["CREDIT", "CREDITS"].includes(unit.trim().toUpperCase())
  return { amount: count(remaining), total: allowance === null ? null : count(allowance), unit: nativeUnitLabel(unit), usd: credits ? usdValue(remaining, profile) : null }
}

/** The native credit balance of the Tavily display, or undefined when it states none. */
function nativeBalance(view: ProviderCardView): ProviderBalance | undefined {
  const credits = view.nativeDisplay?.credits
  if (credits === undefined) return undefined
  if (credits.state === "unavailable") return { status: "Provider unavailable right now" }
  if (credits.remaining !== null) return { figure: nativeFigure(credits.remaining, credits.allowance, "CREDIT", creditProfile(view)) }
  return credits.allowance === null ? undefined : { status: count(credits.allowance) + " credits allowance" }
}

/** A finite pool: counts for credit and request pools, dollars otherwise. */
function finiteBalance(view: ProviderCardView): ProviderBalance {
  if (view.model.state !== "finite" || view.model.remainingUsd === null) return null
  const pool = view.auth.aggregate_pool
  if (pool?.remaining != null && ["CREDIT", "REQUEST"].includes(pool.native_unit.toUpperCase())) {
    return { figure: nativeFigure(pool.remaining, pool.allowance, pool.native_unit, creditProfile(view)) }
  }
  const allowance = view.model.allowanceUsd
  return { figure: { ...figureOf(formatCostTotal(view.model.remainingUsd)), total: allowance === null ? null : formatCostTotal(allowance) } }
}

/** The provider-wide balance the retired card showed, or null when the provider reports none. */
export function providerBalance(view: ProviderCardView): ProviderBalance {
  const native = nativeBalance(view)
  if (native !== undefined) return native
  if (view.model.state === "unmetered") return { status: FREE_TIER }
  if (view.fallback !== null) return { figure: figureOf(formatCostTotal(view.fallback.usd)) }
  if (view.amountText !== null) return { figure: figureOf(view.amountText, true) }
  return finiteBalance(view)
}

/** The figure or the quiet state of one provider balance. */
export function shownBalance(balance: ProviderBalance): { figure: BalanceFigure | null; status: string | null } {
  if (balance === null) return { figure: null, status: null }
  return "figure" in balance ? { figure: balance.figure, status: null } : { figure: null, status: balance.status }
}

function isViewStale(view: ProviderCardView): boolean {
  return (
    view.nativeDisplay?.credits?.stale === true ||
    view.auth.aggregate_pool?.stale === true ||
    view.auth.detail?.stale === true
  )
}

/** The provider notes of the retired card footer, in its order, for the hover text. */
export function providerNotes(view: ProviderCardView): string[] {
  const credits = view.nativeDisplay?.credits
  return [
    view.amountNote,
    credits?.paygo === true ? "Free credits are used up, so further use is billed as you go" : null,
    isViewStale(view) ? "The last provider reading is out of date" : null,
    credits?.localCap == null ? null : "Budget limit " + formatCostTotal(credits.localCap),
  ].filter((note): note is string => note !== null)
}

/** The notes of one key balance: credits above its plan allowance. */
export function keyNotes(remaining: string | null, allowance: string | null): string[] {
  return remaining !== null && aboveAllowance(remaining, allowance) ? [ABOVE_ALLOWANCE_NOTE] : []
}

/** The quiet state of a row without a balance, instead of a bare dash. */
export function emptyBalanceText(providerId: string, key: KeyBalance | null, keyless: boolean, free: boolean): string {
  if (key === null ? keyless : key.authMode === "keyless") return free ? FREE_TIER : "Rate-limited"
  if (providerId === "scrapecreators") return "Not synced"
  const manual = MANUAL_ENTRY_PROVIDERS.includes(providerId)
  if (key !== null && manual) return "Not set"
  if (free) return FREE_TIER
  return manual ? "Not set" : "Not checked"
}

/** Where one key balance comes from, in the card subtitle's words. */
export function keySourceText(balance: NonNullable<KeyBalance["balance"]>): string | null {
  return balanceStatement({ source: balance.source ?? "", manual_anchor: balance.manualAnchor, observed_at: balance.observedAt })
}
