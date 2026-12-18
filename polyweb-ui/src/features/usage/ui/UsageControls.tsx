import { RefreshCw } from "lucide-react"
import { USAGE_WINDOW_LABELS, USAGE_WINDOWS, type UsageWindow } from "@/shared/lib/usageWindow"
import { Button } from "@/shared/ui/button"
import { ProviderSelect } from "@/shared/ui/ProviderSelect"
import type { SelectOption } from "@/shared/ui/select"
import { SegmentedControl } from "@/shared/ui/SegmentedControl"
import { ALL_PROVIDERS } from "../model/usageDashboard"

/** The dashboard toolbar: one shared time window, the provider filter and Refresh. */
export function UsageControls({ window, provider, providerOptions, onWindowChange, onProviderChange, onRefresh }: {
  window: UsageWindow
  provider: string | null
  providerOptions: SelectOption[]
  onWindowChange: (window: UsageWindow) => void
  onProviderChange: (provider: string) => void
  onRefresh: () => void
}) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <SegmentedControl
        ariaLabel="Usage time window" options={USAGE_WINDOWS.map((w) => USAGE_WINDOW_LABELS[w])} value={USAGE_WINDOW_LABELS[window]}
        onChange={(label) => onWindowChange(USAGE_WINDOWS.find((w) => USAGE_WINDOW_LABELS[w] === label) ?? window)}
      />
      <ProviderSelect
        ariaLabel="Provider filter" className="fs-select-trigger w-[184px]" value={provider ?? ALL_PROVIDERS}
        options={providerOptions} onValueChange={onProviderChange}
      />
      <Button type="button" size="form" variant="outline" className="ml-auto" onClick={onRefresh}>
        <RefreshCw className="size-3.5" aria-hidden="true" />Refresh
      </Button>
    </div>
  )
}
