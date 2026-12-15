import { useRef, type KeyboardEvent } from "react"
import { cn } from "cn"
import type { CacheMode } from "@/shared/lib/cacheProvenance"
import { SEGMENT_IDLE, SEGMENT_ITEM, SEGMENT_SELECTED, SEGMENT_TRACK } from "@/shared/ui/segmentStyles"

const OPTIONS: ReadonlyArray<{ value: CacheMode; label: string; title: string }> = [
  { value: "auto", label: "Auto", title: "Use cache when available" },
  { value: "live", label: "Live", title: "Bypass cache and fetch upstream" },
  { value: "cached", label: "Cached", title: "Serve from cache only" },
]
const ARROW_DELTA: Record<string, number> = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }

/** Quiet Carbon Black radiogroup (`Auto | Live | Cached`) matching composer footer controls. */
export function CacheModeControl({ value = "auto", onChange }: { value?: CacheMode; onChange?: (value: CacheMode) => void }) {
  const buttonRefs = useRef<Array<HTMLButtonElement | null>>([])
  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const delta = ARROW_DELTA[event.key]
    if (!delta) return
    event.preventDefault()
    const nextIndex = (index + delta + OPTIONS.length) % OPTIONS.length
    const next = OPTIONS[nextIndex]
    if (!next) return
    onChange?.(next.value)
    buttonRefs.current[nextIndex]?.focus()
  }
  return (
    <div className="flex items-center gap-2">
      <span>Cache</span>
      <div role="radiogroup" aria-label="Cache mode" className={SEGMENT_TRACK}>
        {OPTIONS.map((opt, i) => (
          <button
            key={opt.value} ref={(el) => { buttonRefs.current[i] = el }} type="button" role="radio"
            aria-checked={opt.value === value} tabIndex={opt.value === value ? 0 : -1} title={opt.title}
            onClick={() => onChange?.(opt.value)} onKeyDown={(e) => onKeyDown(e, i)}
            className={cn(SEGMENT_ITEM, "cursor-pointer", opt.value === value ? SEGMENT_SELECTED : SEGMENT_IDLE)}
          >
            {opt.label}
          </button>
        ))}
      </div>
    </div>
  )
}
