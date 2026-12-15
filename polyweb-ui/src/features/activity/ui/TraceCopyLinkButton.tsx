import { Check, Link2 } from "lucide-react"
import { useProjectScopeOptional } from "@/domains/projects"
import { useClipboard } from "@/shared/clipboard/useClipboard"
import { Button } from "@/shared/ui/button"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/shared/ui/tooltip"
import { traceLink } from "../model/useTraceLink"

/**
 * Copies a link that opens this trace on the project's Activity page, for a
 * teammate who can read the project. It needs the open project; without one
 * it renders nothing.
 */
export function TraceCopyLinkButton({ traceId }: { traceId: string }) {
  const scope = useProjectScopeOptional()
  const { copied, copy } = useClipboard({ resetAfterMs: 2000 })
  if (scope === null) return null
  const label = copied ? "Link copied" : "Copy link"
  const Icon = copied ? Check : Link2
  return (
    <>
    <span role="status" className="sr-only">{copied ? "Trace link copied" : ""}</span>
    <Tooltip>
      <TooltipTrigger
        closeOnClick={false}
        render={
          <Button
            type="button"
            variant="outline"
            size="icon"
            aria-label={label}
            onClick={() => void copy(traceLink(window.location.origin, scope.projectId, traceId))}
          />
        }
      >
        <Icon aria-hidden="true" />
      </TooltipTrigger>
      <TooltipContent>{label} for teammates in this project</TooltipContent>
    </Tooltip>
    </>
  )
}
