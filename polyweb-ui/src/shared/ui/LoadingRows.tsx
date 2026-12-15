/** Each later row fades a little, down to this floor so a long list stays visible. */
const MIN_ROW_OPACITY = 0.2

/**
 * Placeholder rows shaped like the content that is loading. Screen readers
 * hear the label once (a polite status); sighted users see quiet bars
 * instead of a "Loading…" line, so the page does not jump when data lands.
 * The pulse runs on one wrapper, so it never fights a row's own fade.
 */
export function LoadingRows({ label, rows = 3, className, rowClassName = "h-9" }: {
  label: string
  rows?: number
  className?: string
  /** Size of each bar; defaults to a table row. Use a shorter bar for a line of text. */
  rowClassName?: string
}) {
  return (
    <div role="status" className={className}>
      <span className="sr-only">{label}</span>
      <div className="space-y-2 animate-pulse motion-reduce:animate-none">
        {Array.from({ length: rows }, (_, index) => (
          <div
            key={index}
            aria-hidden="true"
            className={`${rowClassName} rounded-md bg-[var(--raised)]`}
            style={{ opacity: Math.max(MIN_ROW_OPACITY, 1 - index * 0.2) }}
          />
        ))}
      </div>
    </div>
  )
}
