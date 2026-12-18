import { SegmentedControl } from "@/shared/ui/SegmentedControl"

interface StorageToggleProps<T extends string> {
  label: string
  /** Choice values and their visible labels, in display order. */
  labels: Readonly<Record<T, string>>
  value: T
  disabled: boolean
  onChange: (value: T) => void
}

/** Labeled two- or three-way switch, such as Local or Cloud deployment. */
export function StorageToggle<T extends string>({ label, labels, value, disabled, onChange }: StorageToggleProps<T>) {
  const entries = Object.entries(labels) as Array<[T, string]>
  return (
    <div className="min-w-0">
      <span className="fs-label block">{label}</span>
      <SegmentedControl
        ariaLabel={label} options={entries.map(([, text]) => text)} value={labels[value]} disabled={disabled}
        onChange={(picked) => { const hit = entries.find(([, text]) => text === picked); if (hit) onChange(hit[0]) }}
      />
    </div>
  )
}
