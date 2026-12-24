import { useEffect } from "react"
import type { SettingsField, SettingsValue } from "@/domains/settings"
import { Section } from "@/shared/ui/Section"
import { controlValue } from "../model/settingsDraft"
import {
  SC_CACHE_IDS,
  SC_COST_IDS,
  SC_MAX_CREDITS_ID,
  SC_MULTI_CREDIT_ID,
  SC_PAID_TRANSCRIPT_ID,
  canEnablePaidTranscript,
  paidTranscriptPrereqNote,
  paidTranscriptValidationError,
  scrapecreatorsMaxCreditsFloor,
} from "../model/scrapecreatorsPolicy"
import type { ProjectSettingsController } from "../model/useProjectSettingsController"
import { SettingsFieldRow } from "./SettingsFieldRow"

function pick(byId: ReadonlyMap<string, SettingsField>, ids: readonly string[]): SettingsField[] {
  return ids.map((id) => byId.get(id)).filter((field): field is SettingsField => field !== undefined)
}

interface RowMeta {
  floor: ReturnType<typeof scrapecreatorsMaxCreditsFloor>
  paidAllowed: boolean
  paidNote: string | null
  paidError: string | null
}

function rowExtraProps(field: SettingsField, draft: ProjectSettingsController["draft"], meta: RowMeta) {
  if (field.id === SC_MAX_CREDITS_ID) {
    return meta.floor === undefined ? {} : { minFloor: meta.floor }
  }
  if (field.id !== SC_PAID_TRANSCRIPT_ID) return {}
  const paidOn = controlValue(draft, field) === true
  return {
    ...(paidOn || meta.paidAllowed ? {} : { controlDisabled: true }),
    ...(meta.paidNote !== null ? { extraNote: meta.paidNote } : {}),
    ...(meta.paidError !== null ? { crossError: meta.paidError } : {}),
  }
}

function clearPaidIfActive(
  byId: ReadonlyMap<string, SettingsField>,
  controller: ProjectSettingsController,
) {
  const paidField = byId.get(SC_PAID_TRANSCRIPT_ID)
  if (paidField !== undefined && controlValue(controller.draft, paidField) === true) {
    controller.setValue(paidField, false)
  }
}

interface RowsProps {
  rows: readonly SettingsField[]
  controller: ProjectSettingsController
  meta: RowMeta
  onFieldChange: (field: SettingsField, value: SettingsValue) => void
  onInherit: (field: SettingsField) => void
}

function renderScrapeCreatorsRows({ rows, controller, meta, onFieldChange, onInherit }: RowsProps) {
  return (
    <div className="fs-panel divide-y divide-[var(--hairline)]">
      {rows.map((field) => (
        <SettingsFieldRow
          key={field.id}
          field={field}
          draft={controller.draft}
          editable
          pending={controller.pending}
          generation={controller.generation}
          {...rowExtraProps(field, controller.draft, meta)}
          onChange={onFieldChange}
          onInherit={onInherit}
          onValidity={controller.setValidity}
        />
      ))}
    </div>
  )
}

/**
 * Admin-only ScrapeCreators project cost and cache controls.
 *
 * Rendered only for users with `settings.write`; unauthorized users never see
 * disabled controls. Provider-wide concurrency remains installation-owned and
 * is intentionally excluded from project settings.
 */
export function ProjectScrapeCreatorsSection({
  fields,
  controller,
}: {
  fields: readonly SettingsField[]
  controller: ProjectSettingsController
}) {
  const byId = new Map(fields.map((field) => [field.id, field]))
  const costRows = pick(byId, SC_COST_IDS)
  const cacheRows = pick(byId, SC_CACHE_IDS)
  const meta: RowMeta = {
    floor: scrapecreatorsMaxCreditsFloor(byId, controller.draft),
    paidAllowed: canEnablePaidTranscript(byId, controller.draft),
    paidError: paidTranscriptValidationError(byId, controller.draft),
    paidNote: paidTranscriptPrereqNote(byId, controller.draft),
  }
  const { setValidity } = controller

  useEffect(() => {
    setValidity(`${SC_PAID_TRANSCRIPT_ID}:cross`, meta.paidError === null)
    return () => setValidity(`${SC_PAID_TRANSCRIPT_ID}:cross`, true)
  }, [meta.paidError, setValidity])

  if (costRows.length === 0 && cacheRows.length === 0) return null

  const onFieldChange = (field: SettingsField, value: SettingsValue) => {
    controller.setValue(field, value)
    if (field.id === SC_MULTI_CREDIT_ID && value === false) clearPaidIfActive(byId, controller)
  }

  const onInherit = (field: SettingsField) => {
    controller.inherit(field)
    if (field.id === SC_MULTI_CREDIT_ID && field.systemDefault === false) {
      clearPaidIfActive(byId, controller)
    }
  }

  return (
    <div className="space-y-6">
      {costRows.length > 0 && (
        <Section
          title="ScrapeCreators cost controls"
          description="Admin-only credit ceiling and opt-in guards for multi-credit routes and paid AI transcription. Provider-wide concurrency is installation-owned."
        >
          {renderScrapeCreatorsRows({ rows: costRows, controller, meta, onFieldChange, onInherit })}
        </Section>
      )}
      {cacheRows.length > 0 && (
        <Section
          title="ScrapeCreators cache controls"
          description="Admin opt-in for ScrapeCreators upstream cache reads and extended Fetch TTL; unrelated providers keep their own Fetch TTL."
        >
          {renderScrapeCreatorsRows({ rows: cacheRows, controller, meta, onFieldChange, onInherit })}
        </Section>
      )}
    </div>
  )
}
