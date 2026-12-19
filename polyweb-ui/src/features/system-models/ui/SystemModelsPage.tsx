import { useCallback, useEffect, useRef, useState } from "react"
import { RefreshCw } from "lucide-react"
import {
  ACTIVE_CAPABILITIES, CAPABILITY_COPY, bindingSummary, getSystemModelsConfig, updateSystemModelsConfig,
  type SystemModelsConfigResponse,
} from "@/domains/models"
import { isConflict, isForbidden } from "@/shared/api/conflict"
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
            <p className="text-[13px] font-medium text-[var(--text-strong)]">{CAPABILITY_COPY[cap].title}</p>
            <p className="text-[12px] text-[var(--muted)]">{CAPABILITY_COPY[cap].description}</p>
            <p className="pt-1 text-[12px] text-[var(--text)]">{bindingSummary(binding, preset?.label ?? null)}</p>
          </div>
        )
      })}
    </div>
  )
}

function renderAlertBanner(message: string, actionLabel: string, busy: boolean, onAction: () => void) {
  return (
    <div role="alert" className="fs-panel flex flex-wrap items-center justify-between gap-3 p-4 text-[13px] text-[var(--status-danger)]">
      <span>{message}</span>
      <Button variant="outline" size="form" disabled={busy} onClick={onAction}>{actionLabel}</Button>
    </div>
  )
}

function renderLoadState(config: SystemModelsConfigResponse | null, resource: ScopedResource<SystemModelsConfigResponse>, busy: boolean, onRetry: () => void) {
  if (config !== null) return null
  if (resource.status === "error") {
    return renderAlertBanner(`Model settings could not be loaded: ${errorMessage(resource.error, "Unavailable")}`, "Retry", busy, onRetry)
  }
  return <p role="status" className="text-[13px] text-[var(--muted)]">Loading model settings…</p>
}

function formatSaveError(err: unknown): string {
  return isForbidden(err) ? "You do not have permission to change model settings." : errorMessage(err, "Could not save model settings")
}

function useSystemModelsShell() {
  const load = useCallback((signal: AbortSignal) => getSystemModelsConfig(signal), [])
  const resource = useScopedResource<SystemModelsConfigResponse>({ scopeKey: "system-models", load })
  const [saved, setSaved] = useState<SystemModelsConfigResponse | null>(null)
  const [allowDraft, setAllowDraft] = useState<boolean | null>(null)
  const [saving, setSaving] = useState(false)
  const [refreshing, setRefreshing] = useState(false)
  const [conflict, setConflict] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const mountedRef = useRef(true)
  const savingRef = useRef(false)
  const refreshingRef = useRef(false)
  const reloadSeqRef = useRef(0)

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])

  const loaded = resource.status === "ready" ? resource.data : null
  const config = saved ?? loaded
  const allowPrivate = allowDraft ?? (config ? config.allow_private_endpoints : true)
  const changeCount = config !== null && allowPrivate !== config.allow_private_endpoints ? 1 : 0
  const busy = saving || refreshing

  const reload = () => {
    if (savingRef.current) return
    const seq = ++reloadSeqRef.current
    refreshingRef.current = true
    setRefreshing(true)
    setError(null)
    setConflict(false)
    void resource.reload().then((fresh) => {
      if (!mountedRef.current || reloadSeqRef.current !== seq) return
      if (fresh !== undefined) { setSaved(null); setAllowDraft(null) }
      else setError("Model settings could not be refreshed. Try again.")
    }).finally(() => {
      if (reloadSeqRef.current === seq) {
        refreshingRef.current = false
        if (mountedRef.current) setRefreshing(false)
      }
    })
  }

  const isLocked = () => savingRef.current || refreshingRef.current

  const save = async () => {
    if (!config || changeCount === 0 || isLocked()) return
    ++reloadSeqRef.current
    savingRef.current = true
    setSaving(true)
    setError(null)
    setConflict(false)
    try {
      const next = await updateSystemModelsConfig({ expected_revision: config.revision, allow_private_endpoints: allowPrivate })
      if (!mountedRef.current) return
      setSaved(next)
      setAllowDraft(null)
    } catch (err) {
      if (!mountedRef.current) return
      if (isConflict(err)) setConflict(true)
      else setError(formatSaveError(err))
    } finally {
      savingRef.current = false
      if (mountedRef.current) setSaving(false)
    }
  }

  const discard = () => { setAllowDraft(null); setError(null); setConflict(false) }
  return { resource, config, allowPrivate, setAllowDraft, changeCount, busy, conflict, error, reload, save, discard }
}

/** Installation-wide Model & Intelligence Registry screen (`/system/models`). */
export function SystemModelsPage() {
  const s = useSystemModelsShell()
  return (
    <section className="flex flex-1 flex-col space-y-6 pb-24">
      <PageHeader
        title="Models"
        description="Shared embeddings, reranking, and decisions models across every project"
        actions={<Button variant="outline" size="form" disabled={s.busy} onClick={s.reload}><RefreshCw className="size-3.5" aria-hidden />Refresh</Button>}
      />
      {renderLoadState(s.config, s.resource, s.busy, s.reload)}
      {s.conflict && renderAlertBanner("Model settings changed in another session. Reload the latest configuration before saving again.", "Reload settings", s.busy, s.reload)}
      {s.error && <p role="alert" className="text-[13px] text-[var(--status-danger)]">{s.error}</p>}
      {s.config !== null && (
        <>
          {renderCapabilitySummary(s.config)}
          <PrivateEndpointsPanel checked={s.allowPrivate} disabled={s.busy} onChange={s.setAllowDraft} />
          <SettingsSaveBar changeCount={s.changeCount} invalidCount={0} pending={s.busy} onDiscard={s.discard} onSave={() => void s.save()} />
        </>
      )}
    </section>
  )
}
