import { AlertTriangle } from "lucide-react"
import { CAPABILITY_COPY, CapabilityBindingEditor, CapabilityTester, isBindingActive, type ActiveCapability } from "@/domains/models"
import { Switch } from "@/shared/ui/Switch"
import type { SystemModelsController } from "../model/useSystemModelsController"

function renderFingerprintWarning(fingerprint: string | null) {
  return (
    <div role="status" className="flex items-start gap-2 rounded-md border border-[color-mix(in_srgb,var(--status-warning)_40%,transparent)] bg-[var(--surface)] px-3 py-2 text-[12px] text-[var(--status-warning)]">
      <AlertTriangle aria-hidden="true" className="mt-0.5 size-4 shrink-0" />
      <span>
        Saving this embedding change starts a fresh vector namespace. Entries cached under the current fingerprint
        {fingerprint ? <> <span className="font-mono">{fingerprint}</span></> : null} stop matching semantically
      </span>
    </div>
  )
}

function renderStudio(ctrl: SystemModelsController, capability: ActiveCapability) {
  const draft = ctrl.view?.drafts[capability]
  const hasErrors = ctrl.view ? Object.keys(ctrl.view.errors[capability]).length > 0 : false
  if (!draft) return null
  return (
    <section aria-label={`${CAPABILITY_COPY[capability].label} studio`} className="fs-panel space-y-3 p-5">
      <div>
        <h3 className="fs-section-title">Test {CAPABILITY_COPY[capability].label.toLowerCase()}</h3>
        <p className="mt-0.5 text-[12px] text-[var(--muted)]">Runs the unsaved draft against sample input; nothing is saved</p>
      </div>
      <CapabilityTester key={`${capability}-${ctrl.generation}`} idPrefix={`models-${capability}`} capability={capability} draft={draft} disabled={ctrl.busy || hasErrors} />
    </section>
  )
}

/** One capability: on/off switch, fingerprint warning, binding editor, and its test studio. */
export function CapabilityPanel({ ctrl, capability }: { ctrl: SystemModelsController; capability: ActiveCapability }) {
  const { loaded, view } = ctrl
  if (!loaded || !view) return null
  const draft = view.drafts[capability], copy = CAPABILITY_COPY[capability], on = isBindingActive(draft)
  return (
    <div className="space-y-6">
      <section aria-label={copy.title} className="fs-panel space-y-5 p-5">
        <div className="flex items-start justify-between gap-4 border-b border-[var(--hairline)] pb-3">
          <div className="min-w-0">
            <h3 className="fs-section-title">{copy.title}</h3>
            <p className="mt-0.5 text-[12px] text-[var(--muted)]">{copy.description}</p>
          </div>
          <Switch checked={on} disabled={ctrl.busy} ariaLabel={`Enable ${copy.label.toLowerCase()}`} onChange={(next) => ctrl.setEnabled(capability, next)} />
        </div>
        {capability === "embedding" && view.fingerprintChanges && renderFingerprintWarning(loaded.embedding_fingerprint)}
        {on ? (
          <CapabilityBindingEditor
            key={`${capability}-${ctrl.generation}`} idPrefix={`models-${capability}`} capability={capability} draft={draft} saved={loaded[capability]}
            presets={loaded.presets} errors={view.errors[capability]} disabled={ctrl.busy} onChange={(next) => ctrl.setDraft(capability, next)}
          />
        ) : <p className="text-[12px] leading-5 text-[var(--muted)]">{copy.offNote}</p>}
      </section>
      {on && renderStudio(ctrl, capability)}
    </div>
  )
}
