import { useRef, type KeyboardEvent } from "react"
import { cn } from "cn"
import type { CacheMode } from "@/shared/lib/cacheProvenance"

const OPTIONS: ReadonlyArray<{ value: CacheMode; label: string; title: string }> = [
  { value: "auto", label: "Auto", title: "Use cache when available" },
  { value: "live", label: "Live", title: "Bypass cache and fetch upstream" },
  { value: "cached", label: "Cached", title: "Serve from cache only" },
]
const ARROW_DELTA: Record<string, number> = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }
const ITEM_BASE =
  "h-full cursor-pointer rounded-[4px] px-2.5 text-[13px] font-medium transition-colors motion-reduce:transition-none focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]/40"
const ITEM_ACTIVE = "bg-[var(--raised)] text-[var(--text-strong)] shadow-[inset_0_1px_0_rgba(255,255,255,0.06)]"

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
      <div role="radiogroup" aria-label="Cache mode" className="inline-flex h-8 items-center gap-0.5 rounded-md border border-[var(--border-subtle)] bg-[var(--surface)] p-0.5">
        {OPTIONS.map((opt, i) => (
          <button
            key={opt.value} ref={(el) => { buttonRefs.current[i] = el }} type="button" role="radio"
            aria-checked={opt.value === value} tabIndex={opt.value === value ? 0 : -1} title={opt.title}
            onClick={() => onChange?.(opt.value)} onKeyDown={(e) => onKeyDown(e, i)}
            className={cn(ITEM_BASE, opt.value === value ? ITEM_ACTIVE : "text-[var(--muted)] hover:text-[var(--text-strong)]")}
          >
            {opt.label}
          </button>
        ))}
      </div>
    </div>
  )
}
