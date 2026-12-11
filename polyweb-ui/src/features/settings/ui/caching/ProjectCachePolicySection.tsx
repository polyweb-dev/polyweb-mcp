import type { SettingsField } from "@/domains/settings"
import { Section } from "@/shared/ui/Section"
import { controlValue } from "../../model/settingsDraft"
import type { ProjectSettingsController } from "../../model/useProjectSettingsController"
import { SettingsFieldRow } from "../SettingsFieldRow"

const CORE_CACHE_FIELD_IDS = [
  "execution.cache_enabled",
  "execution.cache_scope",
  "execution.cache_ttl_seconds",
  "execution.fetch_cache_ttl_seconds",
  "execution.cache_ttl_dynamic_seconds",
  "execution.cache_ttl_evergreen_seconds",
] as const

const SEMANTIC_TOGGLE_ID = "execution.cache_semantic_enabled"
const SEMANTIC_TUNING_FIELD_IDS = [
  "execution.cache_similarity_threshold",
  "execution.cache_fast_accept_threshold",
  "execution.cache_rerank_verify",
  "execution.cache_rerank_threshold",
] as const

function pickFields(
  allFields: readonly SettingsField[],
  orderedIds: readonly string[]
): SettingsField[] {
  const byId = new Map(allFields.map((field) => [field.id, field]))
  return orderedIds
    .map((id) => byId.get(id))
    .filter((field): field is SettingsField => field !== undefined)
}

function booleanDraft(
  fields: readonly SettingsField[],
  controller: ProjectSettingsController,
  id: string
): boolean {
  const field = fields.find((candidate) => candidate.id === id)
  if (!field) return false
  return controlValue(controller.draft, field) === true
}

function renderFieldRows(
  rows: readonly SettingsField[],
  editable: boolean,
  controller: ProjectSettingsController
) {
  return rows.map((field) => (
    <SettingsFieldRow
      key={field.id}
      field={field}
      draft={controller.draft}
      editable={editable}
      pending={controller.pending}
      generation={controller.generation}
      onChange={controller.setValue}
      onInherit={controller.inherit}
      onValidity={controller.setValidity}
    />
  ))
}

/**
 * Project-scoped cache policy controls (enablement, isolation scope, per-category
 * TTLs, and conditional semantic/rerank thresholds).
 */
export function ProjectCachePolicySection({
  fields,
  editable,
  controller,
}: {
  fields: readonly SettingsField[]
  editable: boolean
  controller: ProjectSettingsController
}) {
  const cacheEnabled = booleanDraft(fields, controller, "execution.cache_enabled")
  const semanticEnabled = cacheEnabled && booleanDraft(fields, controller, SEMANTIC_TOGGLE_ID)
  const coreRows = pickFields(
    fields,
    cacheEnabled ? CORE_CACHE_FIELD_IDS : ["execution.cache_enabled"]
  )
  const semanticRows = pickFields(
    fields,
    semanticEnabled ? [SEMANTIC_TOGGLE_ID, ...SEMANTIC_TUNING_FIELD_IDS] : [SEMANTIC_TOGGLE_ID]
  )

  return (
    <div className="space-y-6">
      <Section
        title="Project cache policy"
        description="Controls exact search and canonical URL caching, tenant scope isolation, and category TTLs for this project"
        panel
      >
        <div className="divide-y divide-[var(--hairline)]">
          {renderFieldRows(coreRows, editable, controller)}
        </div>
      </Section>

      {cacheEnabled && semanticRows.length > 0 && (
        <Section
          title="Semantic retrieval and reranking thresholds"
          description="Controls how close a paraphrased query must be to reuse a cached result instead of calling an upstream provider"
          panel
        >
          <div className="divide-y divide-[var(--hairline)]">
            {renderFieldRows(semanticRows, editable, controller)}
          </div>
        </Section>
      )}
    </div>
  )
}
