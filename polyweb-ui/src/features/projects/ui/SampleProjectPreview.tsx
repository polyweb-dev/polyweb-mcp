import { Sparkles } from "lucide-react"
import { Modal } from "@/shared/ui/Modal"
import { Stat } from "@/shared/ui/Stat"
import { Tag } from "@/shared/ui/Tag"
import { SAMPLE_CALLS, SAMPLE_SAVINGS, SAMPLE_STATS } from "../model/sampleProject"

/**
 * What a busy project looks like, for someone whose project is still empty:
 * figures, savings and recent calls. Everything is sample data that exists
 * only in this browser view, and the panel says so at the top.
 */
export function SampleProjectPreview({ onClose }: { onClose: () => void }) {
  return (
    <Modal isOpen onClose={onClose} title="Example: a busy project" maxWidth="2xl">
      <div className="space-y-4">
        <p className="flex items-center gap-2 text-[13px] text-[var(--muted)]">
          <Tag tone="warning">Sample data</Tag>
          Made-up figures to show what you will see once your agents use Polyweb. Nothing here is your project.
        </p>
        <dl className="grid grid-cols-3 gap-3">
          {SAMPLE_STATS.map((stat) => <Stat key={stat.label} {...stat} />)}
        </dl>
        <p className="fs-panel flex items-center gap-2.5 px-4 py-3 text-[14px] text-[var(--text-strong)]">
          <Sparkles aria-hidden="true" className="size-4 text-[var(--accent-seafoam)]" />
          <span>
            Estimated{" "}
            <strong className="font-semibold text-[var(--accent-seafoam)]">
              <span aria-hidden="true">~</span>{SAMPLE_SAVINGS.usd}
            </strong>
            {" "}in avoided provider spend over the last 30 days
            <span className="text-[var(--muted)]"> · {SAMPLE_SAVINGS.callsAvoided} provider calls avoided · cached answers {SAMPLE_SAVINGS.speedup}× faster · Estimate, not an invoice reduction</span>
          </span>
        </p>
        <div className="fs-panel overflow-hidden">
          <table aria-label="Sample recent activity" className="fs-table">
            <thead>
              <tr><th scope="col">Time</th><th scope="col">Operation</th><th scope="col">What happened</th><th scope="col">Latency</th></tr>
            </thead>
            <tbody>
              {SAMPLE_CALLS.map((call) => (
                <tr key={call.when}>
                  <td className="whitespace-nowrap text-[var(--muted)]">{call.when}</td>
                  <td>{call.operation}</td>
                  <td>{call.story}{call.outcome === "Fell back" && <Tag tone="warning" className="ml-2">Fell back</Tag>}</td>
                  <td className="tnum whitespace-nowrap">{call.latency}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </Modal>
  )
}
