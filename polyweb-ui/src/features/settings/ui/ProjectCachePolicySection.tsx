import type { SettingsField } from "@/domains/settings"
import { AdvancedSection } from "@/shared/ui/AdvancedSection"
import { Section } from "@/shared/ui/Section"
import { controlValue } from "../model/settingsDraft"
import type { ProjectSettingsController } from "../model/useProjectSettingsController"
import type { NumericFloor } from "./NumberSettingControl"
import { SettingsFieldRow } from "./SettingsFieldRow"

const CORE_IDS = ["execution.cache_enabled", "execution.cache_scope", "execution.cache_ttl_seconds", "execution.fetch_cache_ttl_seconds"] as const
const CATEGORY_IDS = ["execution.cache_ttl_dynamic_seconds", "execution.cache_ttl_evergreen_seconds"] as const
const SEMANTIC_ID = "execution.cache_semantic_enabled"
const SIMILARITY_ID = "execution.cache_similarity_threshold"
const FAST_ACCEPT_ID = "execution.cache_fast_accept_threshold"
const RERANK_VERIFY_ID = "execution.cache_rerank_verify"
const RERANK_THRESHOLD_ID = "execution.cache_rerank_threshold"

function pick(byId: ReadonlyMap<string, SettingsField>, ids: readonly string[]): SettingsField[] {
  return ids.map((id) => byId.get(id)).filter((field): field is SettingsField => field !== undefined)
}

function isEnabled(byId: ReadonlyMap<string, SettingsField>, controller: ProjectSettingsController, id: string): boolean {
  const field = byId.get(id)
  return field !== undefined && controlValue(controller.draft, field) === true
}

function fastAcceptFloor(byId: ReadonlyMap<string, SettingsField>, controller: ProjectSettingsController): NumericFloor | undefined {
  const similarity = byId.get(SIMILARITY_ID)
  const value = similarity === undefined ? null : controlValue(controller.draft, similarity)
  return typeof value === "number" ? { value, message: `Must be at least the similarity threshold (${value})` } : undefined
}

function semanticIds(semantic: boolean, rerankVerify: boolean): readonly string[] {
  if (!semantic) return [SEMANTIC_ID]
  return rerankVerify
    ? [SEMANTIC_ID, SIMILARITY_ID, FAST_ACCEPT_ID, RERANK_VERIFY_ID, RERANK_THRESHOLD_ID]
    : [SEMANTIC_ID, SIMILARITY_ID, FAST_ACCEPT_ID, RERANK_VERIFY_ID]
}

function buildPolicyView(fields: readonly SettingsField[], controller: ProjectSettingsController) {
  const byId = new Map(fields.map((field) => [field.id, field]))
  const cacheEnabled = isEnabled(byId, controller, "execution.cache_enabled")
  const semanticEnabled = cacheEnabled && isEnabled(byId, controller, SEMANTIC_ID)
  const rerankVerify = semanticEnabled && isEnabled(byId, controller, RERANK_VERIFY_ID)
  return {
    cacheEnabled,
    coreRows: pick(byId, cacheEnabled ? CORE_IDS : ["execution.cache_enabled"]),
    semanticRows: pick(byId, semanticIds(semanticEnabled, rerankVerify)),
    categoryRows: pick(byId, CATEGORY_IDS),
    floor: semanticEnabled ? fastAcceptFloor(byId, controller) : undefined,
  }
}

function renderPolicyRows(
  rows: readonly SettingsField[],
  editable: boolean,
  controller: ProjectSettingsController,
  floor?: NumericFloor
) {
  return (
    <div className="fs-panel divide-y divide-[var(--hairline)]">
      {rows.map((field) => {
        const floorProps = field.id === FAST_ACCEPT_ID && floor !== undefined ? { minFloor: floor } : {}
        return (
          <SettingsFieldRow
            key={field.id}
            field={field}
            draft={controller.draft}
            editable={editable}
            pending={controller.pending}
            generation={controller.generation}
            {...floorProps}
            onChange={controller.setValue}
            onInherit={controller.inherit}
            onValidity={controller.setValidity}
          />
        )
      })}
    </div>
  )
}

/** Project-scoped cache policy: core lifetimes/scope, conditional semantic thresholds, and category lifetimes. */
export function ProjectCachePolicySection({
  fields,
  editable,
  controller,
}: {
  fields: readonly SettingsField[]
  editable: boolean
  controller: ProjectSettingsController
}) {
  const { cacheEnabled, coreRows, semanticRows, categoryRows, floor } = buildPolicyView(fields, controller)

  return (
    <div className="space-y-6 pb-20">
      <Section title="Cache policy" description="Search and fetch caching, scope isolation, and default lifetimes for this project">
        {renderPolicyRows(coreRows, editable, controller)}
      </Section>

      {cacheEnabled && semanticRows.length > 0 && (
        <Section title="Semantic matching" description="Control how close a paraphrased query must be to reuse a cached search result">
          {renderPolicyRows(semanticRows, editable, controller, floor)}
        </Section>
      )}

      {cacheEnabled && categoryRows.length > 0 && (
        <AdvancedSection label="Category lifetimes">
          {renderPolicyRows(categoryRows, editable, controller)}
        </AdvancedSection>
      )}
    </div>
  )
}
