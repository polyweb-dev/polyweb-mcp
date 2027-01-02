import { describe, expect, it } from "vitest"
import type { SettingsField } from "@/domains/settings"
import {
  SC_FETCH_TTL_ID,
  SC_MAX_CREDITS_ID,
  SC_MULTI_CREDIT_ID,
  SC_PAID_TRANSCRIPT_ID,
  canEnablePaidTranscript,
  paidTranscriptPrereqNote,
  paidTranscriptValidationError,
  scrapecreatorsInvalidFieldIds,
  scrapecreatorsMaxCreditsFloor,
} from "./scrapecreatorsPolicy"

function field(id: string, effectiveValue: unknown): SettingsField {
  return {
    id,
    section: "execution",
    attribute: id.split(".")[1] ?? id,
    effectiveValue: effectiveValue as SettingsField["effectiveValue"],
    provenance: "system_default",
    systemDefault: effectiveValue as SettingsField["systemDefault"],
    projectOverride: null,
    overrideAllowed: true,
    systemLimit: null,
    constraintApplied: false,
  }
}

function mapOf(maxCredits: number, multiCredit: boolean, paidTranscript: boolean) {
  return new Map<string, SettingsField>([
    [SC_MAX_CREDITS_ID, field(SC_MAX_CREDITS_ID, maxCredits)],
    [SC_MULTI_CREDIT_ID, field(SC_MULTI_CREDIT_ID, multiCredit)],
    [SC_PAID_TRANSCRIPT_ID, field(SC_PAID_TRANSCRIPT_ID, paidTranscript)],
  ])
}

describe("scrapecreatorsPolicy", () => {
  it("leaves max credits floor unset under default-safe single-credit settings", () => {
    const byId = mapOf(1, false, false)
    expect(scrapecreatorsMaxCreditsFloor(byId, {})).toBeUndefined()
    expect(canEnablePaidTranscript(byId, {})).toBe(false)
    expect(paidTranscriptValidationError(byId, {})).toBeNull()
    expect(paidTranscriptPrereqNote(byId, {})).toMatch(/at least 10/)
  })

  it("raises max credits floor to 2 when multi-credit is enabled", () => {
    const byId = mapOf(1, false, false)
    const draft = { [SC_MULTI_CREDIT_ID]: true }
    expect(scrapecreatorsMaxCreditsFloor(byId, draft)).toMatchObject({ value: 2 })
    expect(canEnablePaidTranscript(byId, draft)).toBe(false)
  })

  it("allows paid transcription only with multi-credit enabled and a bounded cap of 10..100", () => {
    const byId = mapOf(1, false, false)
    const eligible = {
      [SC_MULTI_CREDIT_ID]: true,
      [SC_MAX_CREDITS_ID]: 15,
    }
    expect(canEnablePaidTranscript(byId, eligible)).toBe(true)
    expect(paidTranscriptPrereqNote(byId, eligible)).toBeNull()

    const unbounded = {
      ...eligible,
      [SC_MAX_CREDITS_ID]: 101,
    }
    expect(canEnablePaidTranscript(byId, unbounded)).toBe(false)
  })

  it("flags cross-field validation errors if paid transcription loses multi-credit or drops below 10", () => {
    const byId = mapOf(15, true, true)
    expect(scrapecreatorsMaxCreditsFloor(byId, {})).toMatchObject({ value: 10 })
    expect(paidTranscriptValidationError(byId, {})).toBeNull()

    const noMulti = { [SC_MULTI_CREDIT_ID]: false }
    expect(paidTranscriptValidationError(byId, noMulti)).toMatch(/multi-credit/i)

    const lowCap = { [SC_MAX_CREDITS_ID]: 5 }
    expect(paidTranscriptValidationError(byId, lowCap)).toMatch(/10–100/)
  })

  it("derives invalid ScrapeCreators field IDs purely from draft and fields across tabs", () => {
    const fields = [
      field(SC_MAX_CREDITS_ID, 1),
      field(SC_MULTI_CREDIT_ID, false),
      field(SC_PAID_TRANSCRIPT_ID, false),
      field(SC_FETCH_TTL_ID, 0),
    ]
    expect(scrapecreatorsInvalidFieldIds(fields, {})).toEqual([])
    expect(scrapecreatorsInvalidFieldIds(fields, { [SC_MULTI_CREDIT_ID]: true })).toEqual([
      SC_MAX_CREDITS_ID,
    ])
    expect(
      scrapecreatorsInvalidFieldIds(fields, {
        [SC_MULTI_CREDIT_ID]: true,
        [SC_MAX_CREDITS_ID]: 2,
      }),
    ).toEqual([])
    expect(
      scrapecreatorsInvalidFieldIds(fields, {
        [SC_PAID_TRANSCRIPT_ID]: true,
        [SC_MULTI_CREDIT_ID]: true,
        [SC_MAX_CREDITS_ID]: 5,
      }),
    ).toEqual([SC_MAX_CREDITS_ID, SC_PAID_TRANSCRIPT_ID])
    expect(
      scrapecreatorsInvalidFieldIds(fields, {
        [SC_FETCH_TTL_ID]: -1,
      }),
    ).toEqual([SC_FETCH_TTL_ID])
  })
})
