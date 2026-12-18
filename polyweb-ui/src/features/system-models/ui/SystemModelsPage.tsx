import { useCallback, useState } from "react"
import { RefreshCw } from "lucide-react"
import {
  ACTIVE_CAPABILITIES, CAPABILITY_COPY, bindingSummary, getSystemModelsConfig, updateSystemModelsConfig,
  type SystemModelsConfigResponse,
} from "@/domains/models"
import { errorMessage } from "@/shared/api/http"
import { useScopedResource, type ScopedResource } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { PageHeader } from "@/shared/ui/PageHeader"
import { SettingsSaveBar } from "@/shared/ui/SettingsSaveBar"
import { PrivateEndpointsPanel } from "./PrivateEndpointsPanel"

function renderCapabilitySummary(config: SystemModelsConfigResponse) {
  return (
    <div className="grid gap-3 md:grid-cols-3">
      {ACTIVE_CAPABILITIES.map((cap) => {
        const binding = config[cap]
        const preset = config.presets.find((p) => p.id === binding.provider_preset) ?? null
        return (
          <div key={cap} className="fs-panel space-y-1 p-4">
            <p className="text-[13px] font-medium text-[var(--ink)]">{CAPABILITY_COPY[cap].title}</p>
            <p className="text-[12px] text-[var(--muted)]">{CAPABILITY_COPY[cap].description}</p>
            <p className="pt-1 font-mono text-[12px] text-[var(--ink-secondary)]">{bindingSummary(binding, preset?.label ?? null)}</p>
          </div>
        )
      })}
    </div>
  )
}

function renderLoadState(config: SystemModelsConfigResponse | null, resource: ScopedResource<SystemModelsConfigResponse>, onRetry: () => void) {
  if (config !== null) return null
  if (resource.status === "error") {
    return (
      <div role="alert" className="fs-panel flex flex-wrap items-center justify-between gap-3 p-4 text-[13px] text-[var(--status-danger)]">
        <span>Model settings could not be loaded: {errorMessage(resource.error, "Unavailable")}</span>
        <Button variant="outline" size="form" onClick={onRetry}>Retry</Button>
      </div>
    )
  }
  return <p role="status" className="text-[13px] text-[var(--muted)]">Loading model settings…</p>
}

/** Installation-wide Model & Intelligence Registry screen (`/system/models`). */
export function SystemModelsPage() {
  const load = useCallback((signal: AbortSignal) => getSystemModelsConfig(signal), [])
  const resource = useScopedResource<SystemModelsConfigResponse>({ scopeKey: "system-models", load })
  const [saved, setSaved] = useState<SystemModelsConfigResponse | null>(null)
  const [allowDraft, setAllowDraft] = useState<boolean | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const config = saved ?? (resource.status === "ready" ? resource.data : null)
  const allowPrivate = allowDraft ?? config?.allow_private_endpoints ?? true
  const changeCount = config !== null && allowPrivate !== config.allow_private_endpoints ? 1 : 0

  const save = async () => {
    if (!config || changeCount === 0) return
    setSaving(true)
    setError(null)
    try {
      setSaved(await updateSystemModelsConfig({ expected_revision: config.revision, allow_private_endpoints: allowPrivate }))
      setAllowDraft(null)
    } catch (err) {
      setError(errorMessage(err, "Could not save model settings"))
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="flex flex-1 flex-col space-y-6">
      <PageHeader
        title="Models"
        description="Shared embeddings, reranking, and decisions models across every project"
        actions={<Button variant="outline" size="form" onClick={() => { setSaved(null); setAllowDraft(null); void resource.reload() }}><RefreshCw className="size-3.5" aria-hidden />Refresh</Button>}
      />
      {renderLoadState(config, resource, () => void resource.reload())}
      {error && <p role="alert" className="text-[13px] text-[var(--status-danger)]">{error}</p>}
      {config !== null && (
        <>
          {renderCapabilitySummary(config)}
          <PrivateEndpointsPanel checked={allowPrivate} disabled={saving} onChange={setAllowDraft} />
          <SettingsSaveBar
            changeCount={changeCount} invalidCount={0} pending={saving}
            onDiscard={() => { setAllowDraft(null); setError(null) }} onSave={() => void save()}
          />
        </>
      )}
    </section>
  )
}
