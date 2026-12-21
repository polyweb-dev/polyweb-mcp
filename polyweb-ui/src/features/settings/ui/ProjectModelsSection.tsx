import { Button } from "@/shared/ui/button"
import { Section } from "@/shared/ui/Section"
import { PROJECT_MODEL_CAPABILITIES } from "../model/projectModelsForm"
import { MODELS_CONFLICT, useProjectModelsController, type ProjectModelsController, type ProjectModelsOptions } from "../model/useProjectModelsController"
import { ProjectModelOverrideCard } from "./ProjectModelOverrideCard"

const DESCRIPTION = "Override the reranker or Decisions model for this project. Embeddings stay system-managed to preserve vector-space consistency."
const NOTE_CLASS = "text-[13px] text-[var(--muted)]"

function pendingText(changeCount: number, invalidCount: number): string {
  if (invalidCount > 0) return `${invalidCount} ${invalidCount === 1 ? "field" : "fields"} to fix`
  return `${changeCount} unsaved ${changeCount === 1 ? "change" : "changes"}`
}

function renderLoadState(ctrl: ProjectModelsController) {
  if (ctrl.resource.status === "error") {
    return (
      <div role="alert" className="flex flex-wrap items-center gap-3">
        <span className={NOTE_CLASS}>Model overrides could not be loaded.</span>
        <Button size="form" variant="outline" onClick={ctrl.reload}>Retry</Button>
      </div>
    )
  }
  return <p role="status" className={NOTE_CLASS}>Loading model overrides…</p>
}

function renderConflict(ctrl: ProjectModelsController) {
  if (!ctrl.conflict) return null
  return (
    <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--status-danger)]">
      <span>{MODELS_CONFLICT}</span>
      <Button size="form" variant="outline" onClick={ctrl.reload}>Reload overrides</Button>
    </div>
  )
}

function renderMessage(ctrl: ProjectModelsController) {
  if (ctrl.error !== null) return <p role="alert" className="break-words text-[var(--status-danger)]">{ctrl.error}</p>
  return ctrl.notice !== null ? <p role="status" className="text-[var(--text)]">{ctrl.notice}</p> : null
}

function renderFooter(ctrl: ProjectModelsController) {
  const dirty = ctrl.canWrite && (ctrl.changeCount > 0 || ctrl.invalidCount > 0)
  if (!dirty && ctrl.error === null && ctrl.notice === null) return null
  return (
    <div className="flex min-h-9 flex-wrap items-center justify-between gap-x-4 gap-y-2">
      <div className="min-w-0 text-[13px]">{renderMessage(ctrl)}</div>
      {dirty && (
        <div role="region" aria-label="Unsaved model overrides" className="ml-auto flex items-center gap-4">
          <span className="tnum text-[13px] text-[var(--muted)]">{pendingText(ctrl.changeCount, ctrl.invalidCount)}</span>
          <div className="flex items-center gap-2">
            <Button size="form" variant="outline" disabled={ctrl.saving} onClick={ctrl.discard}>Discard</Button>
            <Button size="form" disabled={ctrl.saving} aria-busy={ctrl.saving || undefined} onClick={ctrl.save}>Save overrides</Button>
          </div>
        </div>
      )}
    </div>
  )
}

/**
 * Project-level reranker and Decisions model overrides with their own save point,
 * built on the shared model picker. Writes share the project settings revision,
 * so the page passes its revision in and adopts the one each save returns.
 */
export function ProjectModelsSection(props: ProjectModelsOptions) {
  const ctrl = useProjectModelsController(props)
  return (
    <Section title="Model overrides" description={DESCRIPTION}>
      {ctrl.loaded === null ? renderLoadState(ctrl) : (
        <div className="space-y-4">
          {renderConflict(ctrl)}
          <div className="grid grid-cols-1 items-start gap-6 2xl:grid-cols-2">
            {PROJECT_MODEL_CAPABILITIES.map((cap) => <ProjectModelOverrideCard key={cap} ctrl={ctrl} capability={cap} />)}
          </div>
          {renderFooter(ctrl)}
        </div>
      )}
    </Section>
  )
}
