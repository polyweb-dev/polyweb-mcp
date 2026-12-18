import {
  CAPABILITY_COPY, CapabilityBindingEditor, CapabilityTester, bindingSummary, findPreset, type CapabilityBinding, type ModelProviderPreset,
} from "@/domains/models"
import { AdvancedSection } from "@/shared/ui/AdvancedSection"
import { SegmentedControl } from "@/shared/ui/SegmentedControl"
import { Tag, type TagTone } from "@/shared/ui/Tag"
import type { OverrideMode, ProjectModelCapability } from "../model/projectModelsForm"
import type { ProjectModelsController } from "../model/useProjectModelsController"

const LOCKED_KEY_NOTE = "Changing this key needs permission to manage private credentials"
const MODE_LABELS: Record<OverrideMode, string> = { inherit: "Inherit system", custom: "Custom model", off: "Off" }
const MODE_TAGS: Record<OverrideMode, readonly [string, TagTone]> = { inherit: ["System default", "neutral"], custom: ["Project override", "accent"], off: ["Off for this project", "warning"] }
const MODES = Object.keys(MODE_LABELS) as OverrideMode[]

const summaryOf = (binding: CapabilityBinding | null, presets: readonly ModelProviderPreset[]): string =>
  bindingSummary(binding, binding ? (findPreset(presets, binding.provider_preset)?.label ?? null) : null)

function renderNote(text: string, value: string) {
  return (
    <p className="rounded-md border border-[var(--hairline)] bg-[var(--surface)] px-3 py-2 text-[12px] leading-5 text-[var(--muted)]">
      {text} <span className="text-[var(--text)]">{value}</span>
    </p>
  )
}

function renderCustom(ctrl: ProjectModelsController, cap: ProjectModelCapability) {
  const loaded = ctrl.loaded, binding = ctrl.overrides?.[cap].binding
  if (!loaded || !binding || !ctrl.errors) return null
  if (!ctrl.canWrite) return renderNote("Project model:", summaryOf(loaded[cap], ctrl.presets))
  const idPrefix = `project-models-${cap}`
  return (
    <>
      <CapabilityBindingEditor
        key={`${cap}-${ctrl.generation}`} idPrefix={idPrefix} capability={cap} draft={binding} saved={loaded[cap]} presets={ctrl.presets} errors={ctrl.errors[cap]}
        disabled={ctrl.saving} projectId={loaded.project_id} lockedKeyNote={ctrl.canManageKeys ? undefined : LOCKED_KEY_NOTE} onChange={(next) => ctrl.setBinding(cap, next)}
      />
      <AdvancedSection label={`Test ${CAPABILITY_COPY[cap].label.toLowerCase()} override`}>
        <CapabilityTester key={`${cap}-test-${ctrl.generation}`} idPrefix={idPrefix} capability={cap} draft={binding} projectId={loaded.project_id} disabled={ctrl.saving} />
      </AdvancedSection>
    </>
  )
}

function renderBody(ctrl: ProjectModelsController, cap: ProjectModelCapability, mode: OverrideMode) {
  if (mode === "custom") return renderCustom(ctrl, cap)
  if (mode === "off") return <p className="text-[12px] leading-5 text-[var(--muted)]">{CAPABILITY_COPY[cap].offNote}</p>
  return renderNote("Using system default:", summaryOf(ctrl.loaded?.system_defaults?.[cap] ?? null, ctrl.presets))
}

/** One overridable capability: inherit the system model, use the project's own, or switch it off for this project. */
export function ProjectModelOverrideCard({ ctrl, capability }: { ctrl: ProjectModelsController; capability: ProjectModelCapability }) {
  const override = ctrl.overrides?.[capability]
  if (!override) return null
  const copy = CAPABILITY_COPY[capability], [tagText, tagTone] = MODE_TAGS[override.mode]
  return (
    <section aria-label={`${copy.label} override`} className="fs-panel flex min-w-0 flex-col gap-4 p-5">
      <div className="flex items-start justify-between gap-3 border-b border-[var(--hairline)] pb-3">
        <div className="min-w-0">
          <h4 className="fs-section-title">{copy.title}</h4>
          <p className="mt-0.5 text-[12px] text-[var(--muted)]">{copy.description}</p>
        </div>
        <Tag tone={tagTone}>{tagText}</Tag>
      </div>
      {ctrl.canWrite && (
        <SegmentedControl
          ariaLabel={`${copy.label} source`} options={MODES.map((m) => MODE_LABELS[m])} value={MODE_LABELS[override.mode]} disabled={ctrl.saving}
          onChange={(label) => { const mode = MODES.find((m) => MODE_LABELS[m] === label); if (mode) ctrl.setMode(capability, mode) }}
        />
      )}
      {renderBody(ctrl, capability, override.mode)}
    </section>
  )
}
