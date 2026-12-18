import { Button } from "@/shared/ui/button"
import { Section } from "@/shared/ui/Section"
import { MODELS_CONFLICT, useProjectCacheModelsController, type ProjectCacheModelsOptions } from "../model/useProjectCacheModelsController"

export function ProjectCacheModelsSection(props: ProjectCacheModelsOptions & { canWrite: boolean }) {
  const { canWrite, ...options } = props
  const ctrl = useProjectCacheModelsController(options)
  return (
    <Section title="Cache model overrides" description="Legacy cache model overrides are migrating to the shared Models registry.">
      {ctrl.conflict && <p role="alert" className="text-[13px] text-[var(--status-danger)]">{MODELS_CONFLICT}</p>}
      {ctrl.loaded === null ? (
        <p role="status" className="text-[13px] text-[var(--muted)]">Loading cache models…</p>
      ) : (
        <div className="flex items-center justify-between text-[13px] text-[var(--muted)]">
          <span>Revision {ctrl.loaded.revision}</span>
          <Button size="form" variant="outline" disabled={!canWrite && ctrl.saving} onClick={ctrl.reload}>Reload</Button>
        </div>
      )}
    </Section>
  )
}
