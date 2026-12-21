import { OTEL_PROTOCOLS, type StorageConfigResponse } from "@/domains/storage"
import { NumericField } from "@/shared/ui/NumericField"
import { SecretSlot } from "@/shared/ui/SecretSlot"
import { TextField } from "@/shared/ui/TextField"
import { DEPLOYMENT_LABELS, PROTOCOL_OPTIONS } from "../model/storageCatalog"
import type { OtelDraft } from "../model/storageForm"
import type { SystemStorageController } from "../model/useSystemStorageController"
import { PrivateEndpointNotice } from "./PrivateEndpointNotice"
import { StorageSelect } from "./StorageSelect"
import { StorageToggle } from "./StorageToggle"

interface OtelExportFieldsProps { ctrl: SystemStorageController; draft: OtelDraft; view: StorageConfigResponse["otel"] }

const HEADERS_HINT = "Single 'Header-Name: value' or JSON object for multiple headers. Kept encrypted in the vault"

/** OTLP collector connection: protocol, endpoint, vault credentials, and batch cadence. */
export function OtelExportFields({ ctrl, draft, view }: OtelExportFieldsProps) {
  const errors = ctrl.errors.otel, patch = (change: Partial<OtelDraft>) => ctrl.patch("otel", change)
  const grpc = draft.protocol === "otlp_grpc"
  return (
    <div className="space-y-4 border-t border-[var(--hairline)] pt-4">
      <StorageToggle label="Deployment" labels={DEPLOYMENT_LABELS} value={draft.deployment_mode} disabled={ctrl.busy} onChange={(deployment_mode) => patch({ deployment_mode })} />
      {!ctrl.allowPrivateEndpoints && draft.deployment_mode === "local" && <PrivateEndpointNotice />}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <StorageSelect id="storage-otel-protocol" label="Protocol" value={draft.protocol} options={PROTOCOL_OPTIONS} allowed={OTEL_PROTOCOLS} disabled={ctrl.busy} onChange={(protocol) => patch({ protocol })} />
        <TextField id="storage-otel-url" label="Collector endpoint" type="url" mono disabled={ctrl.busy} value={draft.endpoint_url} error={errors.endpoint_url}
          placeholder={grpc ? "http://otel-collector:4317" : "http://otel-collector:4318"} onChange={(endpoint_url) => patch({ endpoint_url })} onBlur={() => ctrl.touch("otel", "endpoint_url")} />
        <SecretSlot
          id="storage-otel-key" label="API key" noun="key" configured={view.api_key_configured} value={draft.api_key} clear={draft.clear_api_key} disabled={ctrl.busy}
          hint="Sent as a Bearer token unless the headers set Authorization"
          onChange={(api_key) => patch({ api_key })} onBlur={() => ctrl.touch("otel", "api_key")} onClearChange={(clear_api_key) => patch({ clear_api_key, api_key: "" })}
        />
        <SecretSlot
          id="storage-otel-headers" label="Auth headers" noun="headers" configured={view.auth_headers_configured} value={draft.auth_headers} clear={draft.clear_auth_headers}
          disabled={ctrl.busy} hint={HEADERS_HINT} placeholder={view.auth_headers_configured ? "Enter new headers to rotate" : 'x-honeycomb-team: your-key or {"x-honeycomb-team":"..."}'}
          onChange={(auth_headers) => patch({ auth_headers })} onBlur={() => ctrl.touch("otel", "auth_headers")} onClearChange={(clear_auth_headers) => patch({ clear_auth_headers, auth_headers: "" })}
        />
        <NumericField id="storage-otel-batch" label="Batch export interval (ms)" hint="100–60,000 ms between exports" min={100} step={100} value={draft.batch_export_interval_ms} disabled={ctrl.busy} error={errors.batch_export_interval_ms} onChange={(batch_export_interval_ms) => patch({ batch_export_interval_ms })} onBlur={() => ctrl.touch("otel", "batch_export_interval_ms")} />
      </div>
    </div>
  )
}
