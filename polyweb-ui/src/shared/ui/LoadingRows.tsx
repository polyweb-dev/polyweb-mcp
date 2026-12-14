import { cn } from "cn"

/**
 * Placeholder rows shaped like the content that is loading. Screen readers
 * hear the label once (a polite status); sighted users see quiet bars
 * instead of a "Loading…" line, so the page does not jump when data lands.
 */
export function LoadingRows({ label, rows = 3, className }: { label: string; rows?: number; className?: string }) {
  return (
    <div role="status" className={cn("space-y-2", className)}>
      <span className="sr-only">{label}</span>
      {Array.from({ length: rows }, (_, index) => (
        <div
          key={index}
          aria-hidden="true"
          className="h-9 animate-pulse rounded-md bg-[var(--raised)] motion-reduce:animate-none"
          style={{ opacity: 1 - index * 0.2 }}
        />
      ))}
    </div>
  )
}
