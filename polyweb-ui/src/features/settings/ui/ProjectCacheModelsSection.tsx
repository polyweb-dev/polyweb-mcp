import { Button } from "@/shared/ui/button"
import { Section } from "@/shared/ui/Section"
import { MODELS_CONFLICT, useProjectCacheModelsController, type ProjectCacheModelsController, type ProjectCacheModelsOptions } from "../model/useProjectCacheModelsController"
import { ProjectCacheModelCard } from "./ProjectCacheModelCard"

const DESCRIPTION = "Override the reranker or query volatility classifier for this project. Embeddings stay system-managed to preserve vector-space consistency."
const NOTE_CLASS = "text-[13px] text-[var(--muted)]"

function pendingText(changeCount: number, invalidCount: number): string {
  if (invalidCount > 0) return `${invalidCount} ${invalidCount === 1 ? "field" : "fields"} to fix`
  return `${changeCount} unsaved ${changeCount === 1 ? "change" : "changes"}`
}

function renderLoadState(ctrl: ProjectCacheModelsController) {
  if (ctrl.resource.status === "error") {
    return (
      <div role="alert" className="flex flex-wrap items-center gap-3">
        <span className={NOTE_CLASS}>Cache model overrides could not be loaded.</span>
        <Button size="form" variant="outline" onClick={ctrl.reload}>Retry</Button>
      </div>
    )
  }
  return <p role="status" className={NOTE_CLASS}>Loading cache models…</p>
}

function renderConflict(ctrl: ProjectCacheModelsController) {
  if (!ctrl.conflict) return null
  return (
    <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--status-danger)]">
      <span>{MODELS_CONFLICT}</span>
      <Button size="form" variant="outline" onClick={ctrl.reload}>Reload overrides</Button>
    </div>
  )
}

function renderMessage(ctrl: ProjectCacheModelsController) {
  if (ctrl.error !== null) return <p role="alert" className="break-words text-[var(--status-danger)]">{ctrl.error}</p>
  return ctrl.notice !== null ? <p role="status" className="text-[var(--text)]">{ctrl.notice}</p> : null
}

function renderFooter(ctrl: ProjectCacheModelsController, canWrite: boolean) {
  const dirty = canWrite && (ctrl.changeCount > 0 || ctrl.invalidCount > 0)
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
 * Project-level reranker and volatility classifier overrides with their own
 * save point. Writes share the project settings revision, so the page passes
 * its revision in and adopts the one each save returns.
 */
export function ProjectCacheModelsSection(props: ProjectCacheModelsOptions & { canWrite: boolean }) {
  const { canWrite, ...options } = props
  const ctrl = useProjectCacheModelsController(options)
  return (
    <Section title="Cache model overrides" description={DESCRIPTION}>
      {ctrl.loaded === null ? renderLoadState(ctrl) : (
        <div className="space-y-4">
          {renderConflict(ctrl)}
          <div className="grid grid-cols-1 items-stretch gap-6 xl:grid-cols-2">
            <ProjectCacheModelCard ctrl={ctrl} slot="rerank" canWrite={canWrite} />
            <ProjectCacheModelCard ctrl={ctrl} slot="classifier" canWrite={canWrite} />
          </div>
          {renderFooter(ctrl, canWrite)}
        </div>
      )}
    </Section>
  )
}
