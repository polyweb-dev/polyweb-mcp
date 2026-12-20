/**
 * The one segmented-control look, shared by SegmentedControl, the Playground
 * cache mode radios and pill Tabs: a bordered surface track with a raised
 * selected segment. Every segment keeps the same weight so the selection never
 * shifts the layout.
 */
export const SEGMENT_TRACK =
  "inline-flex h-8 max-w-full items-center gap-0.5 rounded-md border border-[var(--border-subtle)] bg-[var(--surface)] p-0.5"

export const SEGMENT_ITEM =
  "h-full rounded-[4px] px-3 text-[13px] font-medium transition-colors motion-reduce:transition-none focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]/40 disabled:pointer-events-none disabled:cursor-not-allowed disabled:opacity-50"

export const SEGMENT_SELECTED =
  "border border-[var(--segment-selected-border)] bg-[var(--raised)] text-[var(--text-strong)] shadow-[inset_0_1px_0_rgba(255,255,255,0.06)]"

export const SEGMENT_IDLE = "border border-transparent text-[var(--muted)] hover:text-[var(--text-strong)]"
