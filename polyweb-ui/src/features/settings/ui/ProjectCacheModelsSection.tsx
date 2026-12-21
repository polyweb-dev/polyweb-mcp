import { Button } from "@/shared/ui/button"
import { Section } from "@/shared/ui/Section"
import { MODELS_CONFLICT, useProjectCacheModelsController, type ProjectCacheModelsOptions } from "../model/useProjectCacheModelsController"

export function ProjectCacheModelsSection(props: ProjectCacheModelsOptions & { canWrite: boolean }) {
  const { canWrite, ...options } = props
  const ctrl = useProjectCacheModelsController(options)
  return (
    <Section title="Model overrides" description="Project model overrides are managed in the shared Models registry.">
      {ctrl.conflict && <p role="alert" className="text-[13px] text-[var(--status-danger)]">{MODELS_CONFLICT}</p>}
      {ctrl.loaded === null ? (
        ctrl.resource.status === "error" ? (
          <div role="alert" className="flex items-center justify-between gap-3 text-[13px] text-[var(--status-danger)]">
            <span>Could not load model override settings.</span>
            <Button size="form" variant="outline" onClick={ctrl.reload}>Retry</Button>
          </div>
        ) : (
          <p role="status" className="text-[13px] text-[var(--muted)]">Loading model overrides…</p>
        )
      ) : (
        <div className="flex items-center justify-between text-[13px] text-[var(--muted)]">
          <span>{canWrite ? "Settings loaded." : "Read-only access."}</span>
          <Button size="form" variant="outline" disabled={ctrl.saving} onClick={ctrl.reload}>Reload</Button>
        </div>
      )}
    </Section>
  )
}
