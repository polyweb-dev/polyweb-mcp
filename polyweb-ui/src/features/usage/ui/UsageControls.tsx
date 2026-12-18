import { RefreshCw } from "lucide-react"
import { USAGE_WINDOW_LABELS, USAGE_WINDOWS, type UsageWindow } from "@/shared/lib/usageWindow"
import { Button } from "@/shared/ui/button"
import { ProviderSelect } from "@/shared/ui/ProviderSelect"
import type { SelectOption } from "@/shared/ui/select"
import { SegmentedControl } from "@/shared/ui/SegmentedControl"
import { ALL_PROVIDERS, USAGE_METRIC_LABELS, USAGE_METRICS, type UsageMetric } from "../model/usageDashboard"

/** The dashboard toolbar: one shared time window, the metric toggle, the provider filter and Refresh. */
export function UsageControls({ window, metric, provider, providerOptions, onWindowChange, onMetricChange, onProviderChange, onRefresh }: {
  window: UsageWindow
  metric: UsageMetric
  provider: string | null
  providerOptions: SelectOption[]
  onWindowChange: (window: UsageWindow) => void
  onMetricChange: (metric: UsageMetric) => void
  onProviderChange: (provider: string) => void
  onRefresh: () => void
}) {
  return (
    <div className="flex flex-wrap items-center gap-2">
      <SegmentedControl
        ariaLabel="Usage time window" options={USAGE_WINDOWS.map((w) => USAGE_WINDOW_LABELS[w])} value={USAGE_WINDOW_LABELS[window]}
        onChange={(label) => onWindowChange(USAGE_WINDOWS.find((w) => USAGE_WINDOW_LABELS[w] === label) ?? window)}
      />
      <SegmentedControl
        ariaLabel="Usage metric" options={USAGE_METRICS.map((m) => USAGE_METRIC_LABELS[m])} value={USAGE_METRIC_LABELS[metric]}
        onChange={(label) => onMetricChange(USAGE_METRICS.find((m) => USAGE_METRIC_LABELS[m] === label) ?? metric)}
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
