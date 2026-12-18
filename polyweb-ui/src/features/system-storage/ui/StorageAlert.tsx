import { Button } from "@/shared/ui/button"

interface StorageAlertProps {
  text: string
  actionLabel?: string
  onAction?: () => void
  disabled?: boolean
}

const scrollIntoView = (el: HTMLElement | null) => { el?.scrollIntoView?.({ behavior: "smooth", block: "nearest" }) }

/** Page-level failure with an optional recovery action (reload after a conflict, retry a failed load). */
export function StorageAlert({ text, actionLabel, onAction, disabled = false }: StorageAlertProps) {
  return (
    <div ref={scrollIntoView} role="alert" className="mb-4 flex scroll-mt-4 flex-wrap items-center justify-between gap-3 rounded-lg border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--status-danger)]">
      <span>{text}</span>
      {actionLabel !== undefined && onAction !== undefined && <Button type="button" size="form" variant="outline" disabled={disabled} onClick={onAction}>{actionLabel}</Button>}
    </div>
  )
}
