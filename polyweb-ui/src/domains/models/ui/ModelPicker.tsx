import { useState } from "react"
import { AlertCircle } from "lucide-react"
import { Button } from "@/shared/ui/button"
import { TextField } from "@/shared/ui/TextField"
import { discoveryErrorText } from "../model/modelFormat"
import type { DiscoveredModel, ModelDiscoveryResponse } from "../model/modelsTypes"
import type { IdleReason, ModelDiscovery } from "../model/useModelDiscovery"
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

const MUTED = "text-[12px] text-[var(--muted)]"
const IDLE_TEXT: Record<IdleReason, string> = {
  provider: "Choose a provider to list its models",
  endpoint: "Enter an endpoint URL to list its models",
}

/** An empty catalog, with the server's explanation when it gave one (a static or optional catalog). */
function emptyText(response: ModelDiscoveryResponse | null): string {
  const why = response?.error?.trim() ? discoveryErrorText(response.error, null) : "No models available"
  return /manually|by hand|below/i.test(why) ? why : `${why}. Enter a model ID below`
}

function renderBody(props: ModelPickerProps, response: ModelDiscoveryResponse | null, onPick: (model: DiscoveredModel) => void) {
  const { discovery, idPrefix, value, disabled = false } = props
  const { state } = discovery
  if (state.status === "idle") return <p className={MUTED}>{IDLE_TEXT[state.reason]}</p>
  if (state.status === "loading") return <p role="status" className={MUTED}>Loading models…</p>
  if (state.status === "error") return renderAlert(state.message, discovery.refresh, disabled)
  if (response && !response.ok) return renderAlert(discoveryErrorText(response.error, response.status_code), discovery.refresh, disabled)
  if (!response || response.models.length === 0) return <p className={MUTED}>{emptyText(response)}</p>
  return <ModelPickerList idPrefix={idPrefix} models={response.models} value={value} disabled={disabled} onSelect={onPick} />
}

/** Whether to offer a hand-typed model id: the server allows it, discovery failed, the catalog is empty, or it waits for a URL. */
function allowsManual(state: ModelDiscovery["state"], response: ModelDiscoveryResponse | null): boolean {
  if (state.status === "error") return true
  if (state.status === "idle") return state.reason === "endpoint"
  if (response === null) return false
  return response.manual_entry_allowed || !response.ok || response.models.length === 0
}

/** The manual field keeps what was typed while it is the chosen model, even when that id is also listed. */
function manualValue(typed: string | null, value: string, listed: boolean): string {
  if (typed !== null && typed.trim() === value) return typed
  return listed ? "" : value
}

/** Live model picker: discovered catalog cards, refresh and reset, failure banner with retry, and a manual model id fallback. */
export function ModelPicker(props: ModelPickerProps) {
  const { idPrefix, discovery, value, disabled = false, onSelect, onReset } = props
  const [typed, setTyped] = useState<string | null>(null)
  const response = discovery.state.status === "ready" ? discovery.state.response : null
  const listed = response?.models.some((m) => m.id === value) ?? false
  const pick = (model: DiscoveredModel) => { setTyped(null); onSelect(model.id, model) }
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Select model</h4>
        <div className="flex items-center gap-2">
          <Button type="button" size="form" variant="outline" disabled={disabled} onClick={() => { setTyped(null); onReset() }}>Reset</Button>
          <Button
            type="button" size="form" variant="outline"
            disabled={disabled || discovery.state.status === "idle" || discovery.state.status === "loading"}
            onClick={discovery.refresh}
          >Refresh</Button>
        </div>
      </div>
      {renderEndpointLine(response)}
      {renderBody(props, response, pick)}
      {allowsManual(discovery.state, response) && (
        <TextField
          id={`${idPrefix}-manual-model`} label="Custom model ID" type="text" mono disabled={disabled} placeholder="provider/model-name"
          hint="Use any model this endpoint serves, even when it is not listed" value={manualValue(typed, value, listed)}
          onChange={(next) => { setTyped(next); onSelect(next.trim(), null) }}
        />
      )}
    </div>
  )
}
