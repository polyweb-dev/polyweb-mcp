import React from "react"
import { cn } from "cn"
import { SEGMENT_IDLE, SEGMENT_ITEM, SEGMENT_SELECTED, SEGMENT_TRACK } from "./segmentStyles"

export interface SegmentedControlProps {
  /** Exclusive choices, rendered left to right in the given order. */
  options: readonly string[]
  /** The currently selected option value. */
  value: string
  onChange: (value: string) => void
  /** Accessible group label (also announced with each toggle button). */
  ariaLabel: string
  /** Optional minimum column width override; segments size to their label by default. */
  minColumnWidth?: string
  /** Disables every segment button while an operation is in flight. */
  disabled?: boolean
}

/**
 * Exclusive toggle-button group. Exactly one button exposes
 * `aria-pressed="true"`; the rest expose `aria-pressed="false"`. The
 * selected segment is one neutral surface step, not an accent fill.
 */
export const SegmentedControl: React.FC<SegmentedControlProps> = ({
  options,
  value,
  onChange,
  ariaLabel,
  minColumnWidth,
  disabled = false,
}) => {
  return (
    <div
      role="group"
      aria-label={ariaLabel}
      className={SEGMENT_TRACK}
    >
      {options.map((option) => {
        const isSelected = option === value
        return (
          <button
            key={option}
            type="button"
            aria-pressed={isSelected}
            onClick={() => onChange(option)}
            disabled={disabled}
            className={cn(SEGMENT_ITEM, isSelected ? SEGMENT_SELECTED : SEGMENT_IDLE)}
            style={minColumnWidth ? { minWidth: minColumnWidth } : undefined}
          >
            {option}
          </button>
        )
      })}
    </div>
  )
}
