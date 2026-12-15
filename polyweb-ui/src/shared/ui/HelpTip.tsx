import { CircleHelp } from "lucide-react"
import { Tooltip, TooltipContent, TooltipTrigger } from "./tooltip"

/**
 * A small "?" beside a term that explains it in one plain sentence on hover
 * or focus, so nobody has to leave the page to learn what a word means.
 */
export function HelpTip({ term, children }: { term: string; children: string }) {
  return (
    <Tooltip>
      <TooltipTrigger
        render={
          <button
            type="button"
            aria-label={`What is ${term}?`}
            className="ml-1 inline-grid size-4 place-items-center rounded-full align-middle text-[var(--muted)] hover:text-[var(--text-strong)] focus-visible:ring-2 focus-visible:ring-[var(--signal)] focus-visible:outline-none"
          />
        }
      >
        <CircleHelp aria-hidden="true" className="size-3.5" />
      </TooltipTrigger>
      <TooltipContent className="max-w-64">{children}</TooltipContent>
    </Tooltip>
  )
}
