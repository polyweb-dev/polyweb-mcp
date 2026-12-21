import type { StorageConfigResponse } from "@/domains/storage"
import { NumericField } from "@/shared/ui/NumericField"
import { SecretSlot } from "@/shared/ui/SecretSlot"
import { Switch } from "@/shared/ui/Switch"
import { TextField } from "@/shared/ui/TextField"
import { DEPLOYMENT_LABELS } from "../model/storageCatalog"
import type { VectorDraft } from "../model/storageForm"
import type { SystemStorageController } from "../model/useSystemStorageController"
import { PrivateEndpointNotice } from "./PrivateEndpointNotice"
import { StorageToggle } from "./StorageToggle"
import { VectorCollectionField } from "./VectorCollectionField"

interface VectorEndpointFieldsProps { ctrl: SystemStorageController; draft: VectorDraft; view: StorageConfigResponse["vector"] }

/** Qdrant connection: local or cloud endpoint, collection, vault API key, TLS verification, and timeout. */
export function VectorEndpointFields({ ctrl, draft, view }: VectorEndpointFieldsProps) {
  const errors = ctrl.errors.vector, patch = (change: Partial<VectorDraft>) => ctrl.patch("vector", change)
  const cloud = draft.deployment_mode === "cloud"
  return (
    <div className="space-y-4 border-t border-[var(--hairline)] pt-4">
      <StorageToggle label="Deployment" labels={DEPLOYMENT_LABELS} value={draft.deployment_mode} disabled={ctrl.busy} onChange={(deployment_mode) => patch({ deployment_mode })} />
      {!ctrl.allowPrivateEndpoints && !cloud && <PrivateEndpointNotice />}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <TextField id="storage-vector-url" label="Endpoint URL" type="url" mono disabled={ctrl.busy} value={draft.endpoint_url} error={errors.endpoint_url}
          placeholder={cloud ? "https://xyz.cloud.qdrant.io:6333" : "http://qdrant:6333"} onChange={(endpoint_url) => patch({ endpoint_url })} onBlur={() => ctrl.touch("vector", "endpoint_url")} />
        <VectorCollectionField ctrl={ctrl} draft={draft} view={view} />
        <SecretSlot
          id="storage-vector-key" label="API key" noun="key" configured={view.api_key_configured} value={draft.api_key} clear={draft.clear_api_key} disabled={ctrl.busy}
          hint={cloud ? "Required for Qdrant Cloud" : "Leave empty for a local Qdrant without auth"}
          onChange={(api_key) => patch({ api_key })} onBlur={() => ctrl.touch("vector", "api_key")} onClearChange={(clear_api_key) => patch({ clear_api_key, api_key: "" })}
        />
        <NumericField id="storage-vector-timeout" label="Timeout (s)" hint="0.5–120 seconds per vector request" min={0.5} step={0.5} value={draft.timeout_seconds} disabled={ctrl.busy} error={errors.timeout_seconds} onChange={(timeout_seconds) => patch({ timeout_seconds })} onBlur={() => ctrl.touch("vector", "timeout_seconds")} />
      </div>
      <Switch id="storage-vector-tls" checked={draft.tls_verify} disabled={ctrl.busy} label="Verify TLS certificates" description="Turn off only for a self-signed certificate on a trusted network" onChange={(tls_verify) => patch({ tls_verify })} />
    </div>
  )
}
