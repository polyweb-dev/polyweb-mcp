import { TRACE_CAPTURE_MODES, type StorageConfigResponse } from "@/domains/storage"
import { NumericField } from "@/shared/ui/NumericField"
import { CAPTURE_OPTIONS, OTEL_MODE_CHOICES } from "../model/storageCatalog"
import { exportsOtel, keepsLocalOtel, recordsOtel, type OtelDraft } from "../model/storageForm"
import type { SystemStorageController } from "../model/useSystemStorageController"
import { OtelExportFields } from "./OtelExportFields"
import { StorageChoiceGroup } from "./StorageChoiceGroup"
import { StorageProbeFooter } from "./StorageProbeFooter"
import { StorageSelect } from "./StorageSelect"

interface OtelStoragePanelProps { ctrl: SystemStorageController; draft: OtelDraft; view: StorageConfigResponse["otel"] }

/** Pillar 3: where request traces and logs go, how many are sampled, and how long they are kept. */
export function OtelStoragePanel({ ctrl, draft, view }: OtelStoragePanelProps) {
  const errors = ctrl.errors.otel, patch = (change: Partial<OtelDraft>) => ctrl.patch("otel", change)
  return (
    <section aria-label="Logs and traces" className="fs-panel space-y-5 p-5">
      <div className="border-b border-[var(--hairline)] pb-3">
        <h3 className="fs-section-title">Logs & traces</h3>
        <p className="mt-0.5 text-[12px] text-[var(--muted)]">OpenTelemetry traces and logs of every search and fetch request</p>
      </div>
      <StorageChoiceGroup label="Destination" name="storage-otel-mode" value={draft.mode} options={OTEL_MODE_CHOICES} disabled={ctrl.busy} onChange={(mode) => patch({ mode })} />
      {exportsOtel(draft) && <OtelExportFields ctrl={ctrl} draft={draft} view={view} />}
      {recordsOtel(draft) && (
        <div className={`grid grid-cols-1 gap-4 border-t border-[var(--hairline)] pt-4 ${keepsLocalOtel(draft) ? "xl:grid-cols-3" : "xl:grid-cols-2"}`}>
          <NumericField id="storage-otel-sampling" label="Sampling ratio" hint="0.0–1.0 share of requests traced" min={0} step={0.05} value={draft.sampling_ratio} disabled={ctrl.busy} error={errors.sampling_ratio} onChange={(sampling_ratio) => patch({ sampling_ratio })} onBlur={() => ctrl.touch("otel", "sampling_ratio")} />
          <StorageSelect id="storage-otel-capture" label="Default trace capture" value={draft.default_trace_capture} options={CAPTURE_OPTIONS} allowed={TRACE_CAPTURE_MODES} disabled={ctrl.busy} onChange={(default_trace_capture) => patch({ default_trace_capture })} />
          {keepsLocalOtel(draft) && (
            <NumericField id="storage-otel-retention" label="Retention (days)" hint="1–365 days of local history" min={1} step={1} value={draft.retention_days} disabled={ctrl.busy} error={errors.retention_days} onChange={(retention_days) => patch({ retention_days })} onBlur={() => ctrl.touch("otel", "retention_days")} />
          )}
        </div>
      )}
      <StorageProbeFooter label="Test export" state={ctrl.probes.otel} disabled={ctrl.busy} onTest={() => ctrl.testConnection("otel")} />
    </section>
  )
}
