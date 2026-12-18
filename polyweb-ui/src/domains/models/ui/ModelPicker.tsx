import { AlertCircle } from "lucide-react"
import { Button } from "@/shared/ui/button"
import { TextField } from "@/shared/ui/TextField"
import { discoveryErrorText } from "../model/modelFormat"
import type { DiscoveredModel, ModelDiscoveryResponse } from "../model/modelsTypes"
import type { ModelDiscovery } from "../model/useModelDiscovery"
import { ModelPickerList } from "./ModelPickerList"

export interface ModelPickerProps {
  idPrefix: string
  discovery: ModelDiscovery
  value: string
  disabled?: boolean
  onSelect: (modelId: string, model: DiscoveredModel | null) => void
  onReset: () => void
}

function renderAlert(message: string, onRetry: () => void, disabled: boolean) {
  return (
    <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-[var(--status-danger)]/30 bg-[var(--elevated)] px-3 py-2 text-[12px] text-[var(--status-danger)]">
      <span className="flex min-w-0 items-start gap-2"><AlertCircle aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" /><span className="break-words">{message}</span></span>
      <Button type="button" size="form" variant="outline" disabled={disabled} onClick={onRetry}>Retry</Button>
    </div>
  )
}

function renderEndpointLine(response: ModelDiscoveryResponse | null) {
  if (!response?.endpoint_url) return null
  return (
    <p className="text-[12px] text-[var(--muted)]">
      Models listed by <span className="font-mono break-all text-[var(--text)]">{response.endpoint_url}</span>{response.cached ? " (cached)" : ""}
    </p>
  )
}

function renderBody(props: ModelPickerProps, response: ModelDiscoveryResponse | null) {
  const { discovery, idPrefix, value, disabled = false, onSelect } = props
  const { state } = discovery
  if (state.status === "idle") return <p className="text-[12px] text-[var(--muted)]">Choose a provider to list its models</p>
  if (state.status === "loading") return <p role="status" className="text-[12px] text-[var(--muted)]">Loading models…</p>
  if (state.status === "error") return renderAlert(state.message, discovery.refresh, disabled)
  if (response && !response.ok) return renderAlert(discoveryErrorText(response.error, response.status_code), discovery.refresh, disabled)
  if (!response || response.models.length === 0) return <p className="text-[12px] text-[var(--muted)]">No models available. Enter a model ID below</p>
  return <ModelPickerList idPrefix={idPrefix} models={response.models} value={value} disabled={disabled} onSelect={(model) => onSelect(model.id, model)} />
}

/** Whether to offer a hand-typed model id: the server allows it, discovery failed, or the catalog is empty. */
function allowsManual(state: ModelDiscovery["state"], response: ModelDiscoveryResponse | null): boolean {
  if (state.status === "error") return true
  if (response === null) return false
  return response.manual_entry_allowed || !response.ok || response.models.length === 0
}

/** Live model picker: discovered catalog cards, refresh and reset, failure banner with retry, and a manual model id fallback. */
export function ModelPicker(props: ModelPickerProps) {
  const { idPrefix, discovery, value, disabled = false, onSelect, onReset } = props
  const response = discovery.state.status === "ready" ? discovery.state.response : null
  const listed = response?.models.some((m) => m.id === value) ?? false
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Select model</h4>
        <div className="flex items-center gap-2">
          <Button type="button" size="form" variant="outline" disabled={disabled} onClick={onReset}>Reset</Button>
          <Button type="button" size="form" variant="outline" disabled={disabled || discovery.state.status === "idle"} onClick={discovery.refresh}>Refresh</Button>
        </div>
      </div>
      {renderEndpointLine(response)}
      {renderBody(props, response)}
      {allowsManual(discovery.state, response) && (
        <TextField
          id={`${idPrefix}-manual-model`} label="Custom model ID" type="text" mono disabled={disabled} placeholder="provider/model-name"
          hint="Use any model this endpoint serves, even when it is not listed" value={listed ? "" : value} onChange={(next) => onSelect(next.trim(), null)}
        />
      )}
    </div>
  )
}
