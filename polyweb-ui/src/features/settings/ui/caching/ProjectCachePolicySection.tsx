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
  "execution.cache_ttl_semi_static_seconds",
  "execution.cache_ttl_evergreen_seconds",
] as const

const SEMANTIC_CACHE_FIELD_IDS = [
  "execution.cache_semantic_enabled",
  "execution.cache_similarity_threshold",
  "execution.cache_fast_accept_threshold",
  "execution.cache_rerank_verify",
  "execution.cache_rerank_threshold",
  "execution.fanout_rerank_enabled",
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

function numericDraft(
  fields: readonly SettingsField[],
  controller: ProjectSettingsController,
  id: string,
  fallback: number
): number {
  const field = fields.find((candidate) => candidate.id === id)
  if (!field) return fallback
  const value = controlValue(controller.draft, field)
  return typeof value === "number" && Number.isFinite(value) ? value : fallback
}

function thresholdZoneBar(similarity: number, fastAccept: number) {
  const floor = Math.max(0.5, Math.min(0.99, similarity))
  const fast = Math.max(floor, Math.min(1, fastAccept))
  const rejectPct = Math.round(((floor - 0.5) / 0.5) * 100)
  const grayPct = Math.round(((fast - floor) / 0.5) * 100)
  const acceptPct = Math.max(0, 100 - rejectPct - grayPct)

  return (
    <div className="space-y-1.5 border-b border-[var(--hairline)] px-4 py-3">
      <div className="flex flex-wrap items-center justify-between gap-2 text-[12px]">
        <span className="font-medium text-[var(--text-strong)]">Three-zone semantic matching gate</span>
        <span className="tnum text-[var(--muted)]">
          Reject &lt; {floor.toFixed(2)} · Rerank {floor.toFixed(2)}–{fast.toFixed(2)} · Fast-accept ≥ {fast.toFixed(2)}
        </span>
      </div>
      <div className="flex h-2 w-full overflow-hidden rounded-full bg-[var(--raised)]">
        <div
          style={{ width: `${rejectPct}%`, backgroundColor: "var(--border-subtle)" }}
          title={`Reject zone (< ${floor.toFixed(2)})`}
        />
        <div
          style={{ width: `${grayPct}%`, backgroundColor: "var(--accent-gold)" }}
          title={`Gray zone verified by reranker (${floor.toFixed(2)}–${fast.toFixed(2)})`}
        />
        <div
          style={{ width: `${acceptPct}%`, backgroundColor: "var(--accent-seafoam)" }}
          title={`Fast-accept zone (≥ ${fast.toFixed(2)})`}
        />
      </div>
    </div>
  )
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
 * TTLs, and 3-zone semantic/rerank thresholds). Writes through the unified
 * project settings save bar.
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
  const coreRows = pickFields(fields, CORE_CACHE_FIELD_IDS)
  const semanticRows = pickFields(fields, SEMANTIC_CACHE_FIELD_IDS)
  const simFloor = numericDraft(fields, controller, "execution.cache_similarity_threshold", 0.85)
  const fastAccept = numericDraft(fields, controller, "execution.cache_fast_accept_threshold", 0.94)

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

      <Section
        title="Semantic retrieval and reranking thresholds"
        description="Opt-in semantic/BM25/hybrid matching backed by the system vector store, embedding model, and reranker below"
        panel
      >
        {thresholdZoneBar(simFloor, fastAccept)}
        <div className="divide-y divide-[var(--hairline)]">
          {renderFieldRows(semanticRows, editable, controller)}
        </div>
      </Section>
    </div>
  )
}
