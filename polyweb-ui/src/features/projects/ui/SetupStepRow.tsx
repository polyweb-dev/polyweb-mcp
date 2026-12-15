import { Check } from "lucide-react"
import { Link } from "react-router"
import type { SetupStep } from "../model/setupSteps"

/** One step of the setup guide: a done mark or a link to do it. */
export function SetupStepRow({ step, index }: { step: SetupStep; index: number }) {
  return (
    <li className="flex h-7 items-center gap-3 text-[13px]">
      <span
        aria-hidden="true"
        className={
          step.done
            ? "grid size-5 place-items-center rounded-full bg-[var(--signal)] text-white"
            : "fs-keycap size-5 min-w-5 rounded-full"
        }
      >
        {step.done ? <Check className="size-3" strokeWidth={2.5} /> : index + 1}
      </span>
      {step.done ? (
        <span className="text-[var(--muted)] line-through decoration-[var(--muted)]/50">
          <span className="sr-only">Done: </span>
          {step.text}
        </span>
      ) : (
        <Link to={step.to} className="fs-link">
          {step.text}
        </Link>
      )}
    </li>
  )
}
