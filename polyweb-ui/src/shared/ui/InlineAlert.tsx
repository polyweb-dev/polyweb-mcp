import { Button } from "./button"

export interface InlineAlertProps {
  text: string
  /** Recovery action beside the message, such as reloading after a conflict or retrying a failed load. */
  actionLabel?: string
  onAction?: () => void
  disabled?: boolean
}

const scrollIntoView = (el: HTMLElement | null) => { el?.scrollIntoView?.({ behavior: "smooth", block: "nearest" }) }

/** Page-level failure banner that scrolls itself into view, with an optional recovery action. */
export function InlineAlert({ text, actionLabel, onAction, disabled = false }: InlineAlertProps) {
  return (
    <div ref={scrollIntoView} role="alert" className="mb-4 flex scroll-mt-4 flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--status-danger)]">
      <span>{text}</span>
      {actionLabel !== undefined && onAction !== undefined && <Button type="button" size="form" variant="outline" disabled={disabled} onClick={onAction}>{actionLabel}</Button>}
    </div>
  )
}
