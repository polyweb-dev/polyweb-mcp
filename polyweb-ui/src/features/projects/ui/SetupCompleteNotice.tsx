import { PartyPopper } from "lucide-react"
import { Button } from "@/shared/ui/button"

/**
 * The moment the getting-started guide is complete: a short "you're all
 * set" in its place, shown once until the person closes it.
 */
export function SetupCompleteNotice({ onDone }: { onDone: () => void }) {
  return (
    <section aria-labelledby="project-setup-done-heading" className="fs-panel flex items-center justify-between gap-4 p-4">
      <div className="flex items-center gap-3">
        <PartyPopper aria-hidden="true" className="size-5 shrink-0 text-[var(--accent-seafoam)]" />
        <div>
          <h3 id="project-setup-done-heading" className="fs-section-title">You're all set</h3>
          <p className="fs-section-description">
            A provider answers searches, you ran your first one, and an agent is connected
          </p>
        </div>
      </div>
      <Button type="button" variant="outline" size="sm" onClick={onDone}>Done</Button>
    </section>
  )
}
