/**
 * Pure validation and cross-field rules for admin-only ScrapeCreators project
 * cost and cache controls. Mirrors the backend invariants in
 * `polyweb.models.projects.validate_scrapecreators_execution_controls`.
 */
import { numericMax, type SettingsField } from "@/domains/settings"
import type { NumericFloor } from "./numericFloor"
import { controlValue, type SettingsDraft } from "./settingsDraft"

export const SC_MAX_CREDITS_ID = "execution.scrapecreators_max_credits_per_call"
export const SC_MULTI_CREDIT_ID = "execution.scrapecreators_multi_credit_enabled"
export const SC_PAID_TRANSCRIPT_ID = "execution.scrapecreators_paid_transcript_enabled"
export const SC_UPSTREAM_CACHE_ID = "execution.scrapecreators_upstream_cache_enabled"
export const SC_FETCH_TTL_ID = "execution.scrapecreators_fetch_cache_ttl_seconds"

export const SC_COST_IDS = [
  SC_MAX_CREDITS_ID,
  SC_MULTI_CREDIT_ID,
  SC_PAID_TRANSCRIPT_ID,
] as const

export const SC_CACHE_IDS = [
  SC_UPSTREAM_CACHE_ID,
  SC_FETCH_TTL_ID,
] as const

export const SC_MULTI_CREDIT_MIN_CAP = 2
export const SC_PAID_TRANSCRIPT_MIN_CAP = 10
export const SC_MAX_CREDITS_UPPER = 100
export const SC_FETCH_TTL_UPPER = 2_592_000

function boolValue(byId: ReadonlyMap<string, SettingsField>, draft: SettingsDraft, id: string): boolean {
  const field = byId.get(id)
  return field !== undefined && controlValue(draft, field) === true
}

function intValue(byId: ReadonlyMap<string, SettingsField>, draft: SettingsDraft, id: string): number | null {
  const field = byId.get(id)
  const raw = field === undefined ? null : controlValue(draft, field)
  return typeof raw === "number" && Number.isInteger(raw) ? raw : null
}

/** Dynamic minimum floor for `max_credits_per_call` driven by enabled cost switches. */
export function scrapecreatorsMaxCreditsFloor(
  byId: ReadonlyMap<string, SettingsField>,
  draft: SettingsDraft,
): NumericFloor | undefined {
  if (boolValue(byId, draft, SC_PAID_TRANSCRIPT_ID)) {
    return {
      value: SC_PAID_TRANSCRIPT_MIN_CAP,
      message: `Paid AI transcription requires at least ${SC_PAID_TRANSCRIPT_MIN_CAP} max credits per call`,
    }
  }
  if (boolValue(byId, draft, SC_MULTI_CREDIT_ID)) {
    return {
      value: SC_MULTI_CREDIT_MIN_CAP,
      message: `Multi-credit operations require at least ${SC_MULTI_CREDIT_MIN_CAP} max credits per call`,
    }
  }
  return undefined
}

/** Whether the Paid AI transcription toggle can be switched on under the current draft. */
export function canEnablePaidTranscript(
  byId: ReadonlyMap<string, SettingsField>,
  draft: SettingsDraft,
): boolean {
  const multi = boolValue(byId, draft, SC_MULTI_CREDIT_ID)
  const maxCredits = intValue(byId, draft, SC_MAX_CREDITS_ID)
  return (
    multi &&
    maxCredits !== null &&
    maxCredits >= SC_PAID_TRANSCRIPT_MIN_CAP &&
    maxCredits <= SC_MAX_CREDITS_UPPER
  )
}

/**
 * Cross-field error on Paid AI transcription when the draft violates the
 * bounded-cap or multi-credit prerequisites.
 */
export function paidTranscriptValidationError(
  byId: ReadonlyMap<string, SettingsField>,
  draft: SettingsDraft,
): string | null {
  if (!boolValue(byId, draft, SC_PAID_TRANSCRIPT_ID)) return null
  if (!boolValue(byId, draft, SC_MULTI_CREDIT_ID)) {
    return "Paid AI transcription requires multi-credit operations to be enabled"
  }
  const maxCredits = intValue(byId, draft, SC_MAX_CREDITS_ID)
  if (maxCredits === null || maxCredits < SC_PAID_TRANSCRIPT_MIN_CAP || maxCredits > SC_MAX_CREDITS_UPPER) {
    return `Paid AI transcription requires a bounded max-credit cap (${SC_PAID_TRANSCRIPT_MIN_CAP}–${SC_MAX_CREDITS_UPPER})`
  }
  return null
}

/** Explanation shown under the Paid AI transcription switch while prerequisites are unmet. */
export function paidTranscriptPrereqNote(
  byId: ReadonlyMap<string, SettingsField>,
  draft: SettingsDraft,
): string | null {
  if (boolValue(byId, draft, SC_PAID_TRANSCRIPT_ID)) return null
  if (canEnablePaidTranscript(byId, draft)) return null
  return `Enable Multi-credit operations and set Max credits per call to at least ${SC_PAID_TRANSCRIPT_MIN_CAP} to allow bounded paid transcription`
}

function isMaxCreditsInvalid(byId: ReadonlyMap<string, SettingsField>, draft: SettingsDraft): boolean {
  const field = byId.get(SC_MAX_CREDITS_ID)
  if (field === undefined) return false
  const maxCredits = intValue(byId, draft, SC_MAX_CREDITS_ID)
  const min = scrapecreatorsMaxCreditsFloor(byId, draft)?.value ?? 1
  const max = Math.min(SC_MAX_CREDITS_UPPER, numericMax(field, SC_MAX_CREDITS_UPPER))
  return maxCredits === null || maxCredits < min || maxCredits > max
}

function isFetchTtlInvalid(byId: ReadonlyMap<string, SettingsField>, draft: SettingsDraft): boolean {
  const field = byId.get(SC_FETCH_TTL_ID)
  if (field === undefined) return false
  const ttl = intValue(byId, draft, SC_FETCH_TTL_ID)
  const max = Math.min(SC_FETCH_TTL_UPPER, numericMax(field, SC_FETCH_TTL_UPPER))
  return ttl === null || ttl < 0 || ttl > max
}

/**
 * Invalid ScrapeCreators field IDs derived purely from `fields` and `draft`, so
 * switching away from the ScrapeCreators tab never clears validation guards.
 */
export function scrapecreatorsInvalidFieldIds(
  fields: readonly SettingsField[],
  draft: SettingsDraft,
): string[] {
  const byId = new Map(fields.map((field) => [field.id, field]))
  const invalid: string[] = []
  if (isMaxCreditsInvalid(byId, draft)) invalid.push(SC_MAX_CREDITS_ID)
  if (paidTranscriptValidationError(byId, draft) !== null) invalid.push(SC_PAID_TRANSCRIPT_ID)
  if (isFetchTtlInvalid(byId, draft)) invalid.push(SC_FETCH_TTL_ID)
  return invalid
}
