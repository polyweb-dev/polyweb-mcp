import type { ProviderAuthLimits } from "@/domains/dashboard"
import { formatCallCost } from "@/domains/providers"
import { normalizeUnitKind, type UnitKind } from "@/shared/api/units"
import type { ManualAmountMode } from "./manualQuotaMath"

export interface ManualUnit {
  unitKind: UnitKind | null
  displayUnit: string | null
  amountMode: ManualAmountMode
}

function usdBudgetOf(auth: ProviderAuthLimits): boolean {
  return [auth.search, auth.fetch].some((record) => {
    const budget = record?.budget
    return budget?.model === "usd" && budget.allowance_unit.trim().toUpperCase() === "USD"
  })
}

function nativeUnitOf(auth: ProviderAuthLimits, providerId: string): string | null {
  const declaredUnit = auth.aggregate_pool?.native_unit ?? auth.detail?.native_unit ?? null
  if (declaredUnit !== null) return declaredUnit
  if (usdBudgetOf(auth)) return "USD"
  return providerId === "exa" ? "USD" : null
}

function displayUnitOf(unitKind: UnitKind): string {
  if (unitKind === "CREDIT") return "credits"
  if (unitKind === "REQUEST") return "requests"
  return unitKind === "FREE" ? formatCallCost(0) : unitKind
}

export function manualUnitFromNative(nativeUnit: string | null | undefined): ManualUnit | null {
  const unitKind = normalizeUnitKind(nativeUnit ?? null)
  if (unitKind === "USD") return { unitKind, displayUnit: "USD", amountMode: "balance" }
  if (unitKind === null) return null
  return { unitKind, displayUnit: displayUnitOf(unitKind), amountMode: "usage" }
}

export function manualUnit(auth: ProviderAuthLimits, providerId: string): ManualUnit {
  return manualUnitFromNative(nativeUnitOf(auth, providerId)) ?? { unitKind: null, displayUnit: null, amountMode: "usage" }
}
