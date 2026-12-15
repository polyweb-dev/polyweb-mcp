import { X } from "lucide-react"
import { useState } from "react"
import { Button } from "@/shared/ui/button"
import { readDismissed, writeDismissed, type SetupStep } from "../model/setupSteps"
import { SampleProjectPreview } from "./SampleProjectPreview"
import { SetupCompleteNotice } from "./SetupCompleteNotice"
import { SetupStepRow } from "./SetupStepRow"

/**
 * Getting-started guide of one project. Each step ticks itself from data the
 * API already serves: a provider that can run, a first trace, a key that an
 * agent has used. When all three are done it says so once; it hides for good
 * when the user closes it.
 * Without `providers.configure` and nothing to run, it asks for an admin.
 */
export function ProjectSetupChecklist({
  accountId,
  projectId,
  canConfigure,
  steps,
}: {
  accountId: string
  projectId: string
  canConfigure: boolean
  steps: SetupStep[]
}) {
  const [dismissed, setDismissed] = useState(() => readDismissed(accountId, projectId))
  const [showExample, setShowExample] = useState(false)
  const doneCount = steps.filter((step) => step.done).length
  const hide = () => {
    writeDismissed(accountId, projectId)
    setDismissed(true)
  }
  if (dismissed) return null
  // The full three-step journey ends with a short celebration; a shorter
  // guide (steps the caller cannot read) just disappears when done.
  if (doneCount === steps.length) return steps.length >= 3 ? <SetupCompleteNotice onDone={hide} /> : null
  const blocked = !canConfigure && steps.find((step) => step.id === "provider")?.done === false
  return (
    <section aria-labelledby="project-setup-heading" className="fs-panel p-4">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h3 id="project-setup-heading" className="fs-section-title">
            Get started
          </h3>
          <p className="fs-section-description">
            {blocked
              ? "Ask a project admin to set up a provider"
              : `${doneCount} of ${steps.length} done. Each step ticks itself once it happens.`}
          </p>
        </div>
        <div className="flex items-center gap-1">
          <Button type="button" variant="ghost" size="sm" onClick={() => setShowExample(true)}>See an example</Button>
          <Button type="button" variant="ghost" size="icon-sm" className="text-[var(--muted)]" aria-label="Hide the setup guide" onClick={hide}>
            <X className="size-4" aria-hidden="true" />
          </Button>
        </div>
      </div>
      {showExample && <SampleProjectPreview onClose={() => setShowExample(false)} />}
      {!blocked && (
        <ol className="mt-3 space-y-1">
          {steps.map((step, index) => (
            <SetupStepRow key={step.text} step={step} index={index} />
          ))}
        </ol>
      )}
    </section>
  )
}
