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

const ZOOM_MIN = 0.7
const ZOOM_SPAN = 0.3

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

function zoomPercent(value: number): number {
  return Math.max(0, Math.min(100, ((value - ZOOM_MIN) / ZOOM_SPAN) * 100))
}

function thresholdZoneBar(similarity: number, fastAccept: number, rerankThreshold: number) {
  const floor = Math.max(0.5, Math.min(0.99, similarity))
  const fast = Math.max(floor, Math.min(1, fastAccept))
  const rejectPct = zoomPercent(floor)
  const fastPct = zoomPercent(fast)
  const grayPct = Math.max(0, fastPct - rejectPct)
  const acceptPct = Math.max(0, 100 - fastPct)

  return (
    <div className="space-y-2.5 border-b border-[var(--hairline)] px-4 py-3.5">
      <div className="flex flex-wrap items-center justify-between gap-2 text-[12px]">
        <span className="font-medium text-[var(--text-strong)]">
          Semantic match zones (cosine 0.70–1.00)
        </span>
        <span className="tnum text-[var(--muted)]">
          Reject &lt; {floor.toFixed(2)} · Rerank {floor.toFixed(2)}–{fast.toFixed(2)} (gate ≥{" "}
          {rerankThreshold.toFixed(2)}) · Fast-accept ≥ {fast.toFixed(2)}
        </span>
      </div>

      <div className="relative pt-1">
        <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-[var(--raised)]">
          <div
            style={{ width: `${rejectPct}%`, backgroundColor: "var(--border-subtle)" }}
            title={`Reject zone (< ${floor.toFixed(2)})`}
          />
          <div
            style={{ width: `${grayPct}%`, backgroundColor: "var(--accent-gold)" }}
            title={`Gray zone verified by reranker (${floor.toFixed(2)}–${fast.toFixed(2)}, min rerank ${rerankThreshold.toFixed(2)})`}
          />
          <div
            style={{ width: `${acceptPct}%`, backgroundColor: "var(--accent-seafoam)" }}
            title={`Fast-accept zone (≥ ${fast.toFixed(2)})`}
          />
        </div>
        <div className="tnum mt-1 flex items-center justify-between text-[10px] text-[var(--muted)]">
          <span>0.70</span>
          <span>Floor {floor.toFixed(2)}</span>
          <span>Fast-accept {fast.toFixed(2)}</span>
          <span>1.00</span>
        </div>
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
 * TTLs, and zoomed 0.70–1.00 3-zone semantic/rerank thresholds).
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
  const simFloor = numericDraft(fields, controller, "execution.cache_similarity_threshold", 0.86)
  const fastAccept = numericDraft(fields, controller, "execution.cache_fast_accept_threshold", 0.96)
  const rerankGate = numericDraft(fields, controller, "execution.cache_rerank_threshold", 0.72)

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
        description="Controls how close a paraphrased query must be to reuse a cached result instead of calling an upstream provider"
        panel
      >
        {thresholdZoneBar(simFloor, fastAccept, rerankGate)}
        <div className="divide-y divide-[var(--hairline)]">
          {renderFieldRows(semanticRows, editable, controller)}
        </div>
      </Section>
    </div>
  )
}
