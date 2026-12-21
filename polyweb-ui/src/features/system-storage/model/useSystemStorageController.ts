/** Controller hook for `/system/storage`: revisioned save across three pillars, deferred validation, vault slots, and probes. */
import { useCallback, useEffect, useRef, useState, type RefObject } from "react"
import {
  STORAGE_PILLARS, getStorageConfig, testStorageConnection, updateStorageConfig,
  type StorageConfigResponse, type StorageConfigUpdate, type StoragePillar, type StorageProbeState,
} from "@/domains/storage"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import { errorMessage } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import {
  buildProbeRequest, buildStorageUpdate, draftFromConfig, pillarChanges, validateDraft,
  type PillarErrors, type StorageDraft, type StorageErrors,
} from "./storageForm"

export const STORAGE_CONFLICT_MESSAGE = "Storage settings changed since you opened this page"
const INIT_STATUS = { saving: false, refreshing: false, conflict: false, error: null as string | null, notice: null as string | null }
type Status = typeof INIT_STATUS
type ProbeMap = Partial<Record<StoragePillar, StorageProbeState>>
type TouchedMap = Partial<Record<StoragePillar, ReadonlySet<string>>>
type SubmittedMap = Partial<Record<StoragePillar, boolean>>
const NO_ERRORS: StorageErrors = { sql: {}, vector: {}, otel: {} }
const NO_CHANGES: Record<StoragePillar, number> = { sql: 0, vector: 0, otel: 0 }
const RESET_KEYS = new Set(["engine", "mode", "input_mode"])
const SKIP_TOUCH = new Set(["deployment_mode", "ssl_mode", "protocol", "tls_verify", "default_trace_capture"])
const errorCount = (errors: StorageErrors, changes: Record<StoragePillar, number>): number =>
  STORAGE_PILLARS.filter((p) => changes[p] > 0).reduce((sum, p) => sum + Object.keys(errors[p]).length, 0)
const visibleErrors = (all: PillarErrors, t: ReadonlySet<string> | undefined, sub: boolean): PillarErrors =>
  sub ? all : Object.fromEntries(Object.entries(all).filter(([k, v]) => v !== undefined && t?.has(k)))

const saveError = (err: unknown): Partial<Status> =>
  isConflict(err) ? { conflict: true } : { error: isForbidden(err) ? "You do not have permission to change storage settings" : errorMessage(err, "Could not save storage settings") }
type View = ReturnType<typeof deriveView>
/** The update to send, or `null` while busy, unloaded, or unchanged. */
function pendingUpdate(busy: boolean, loaded: StorageConfigResponse | null, view: View): StorageConfigUpdate | null {
  if (busy || loaded === null || view.current === null || view.changeCount === 0) return null
  return buildStorageUpdate(loaded.revision, view.current, view.changes, loaded.cache_revision)
}
const savedNotice = (updated: StorageConfigResponse): string =>
  updated.sql.restart_required ? "Storage settings saved. Restart Polyweb to cut over to the new SQL database" : "Storage settings saved"

function dropProbes(prev: ProbeMap, pillars: readonly StoragePillar[]): ProbeMap {
  if (!pillars.some((p) => prev[p] !== undefined)) return prev
  const next = { ...prev }
  for (const p of pillars) delete next[p]
  return next
}

function useProbeRunner(mountedRef: RefObject<boolean>) {
  const [probes, setProbes] = useState<ProbeMap>({})
  const seqRef = useRef<Record<StoragePillar, number>>({ sql: 0, vector: 0, otel: 0 })
  const invalidate = useCallback((pillars: readonly StoragePillar[]) => {
    for (const p of pillars) seqRef.current[p] += 1
    setProbes((prev) => dropProbes(prev, pillars))
  }, [])
  const run = (pillar: StoragePillar, draft: StorageDraft, allErrors: StorageErrors) => {
    const seq = ++seqRef.current[pillar]
    const set = (state: StorageProbeState) => setProbes((prev) => ({ ...prev, [pillar]: state }))
    if (Object.keys(allErrors[pillar]).length > 0) return set({ status: "error", message: "Fix the highlighted fields before testing" })
    set({ status: "testing" })
    const apply = (state: StorageProbeState) => { if (mountedRef.current && seqRef.current[pillar] === seq) set(state) }
    void testStorageConnection(buildProbeRequest(pillar, draft)).then(
      (result) => apply({ status: "done", result }),
      (err: unknown) => apply({ status: "error", message: errorMessage(err, "Connection test failed") }),
    )
  }
  return { probes, invalidate, run }
}

function deriveView(loaded: StorageConfigResponse | null, draft: StorageDraft | null, touched: TouchedMap, submitted: SubmittedMap) {
  const baseline = loaded ? draftFromConfig(loaded) : null, current = draft ?? baseline
  if (!loaded || !baseline || !current) return { current: null, allErrors: NO_ERRORS, errors: NO_ERRORS, changes: NO_CHANGES, changeCount: 0, invalidCount: 0, rawInvalidCount: 0, invalidPillar: null }
  const allErrors = validateDraft(current, loaded.vector.available_engines), changes = pillarChanges(baseline, current)
  const errors: StorageErrors = {
    sql: visibleErrors(allErrors.sql, touched.sql, Boolean(submitted.sql)),
    vector: visibleErrors(allErrors.vector, touched.vector, Boolean(submitted.vector)),
    otel: visibleErrors(allErrors.otel, touched.otel, Boolean(submitted.otel)),
  }
  const invalidPillar = STORAGE_PILLARS.find((p) => changes[p] > 0 && Object.keys(allErrors[p]).length > 0) ?? null
  return { current, allErrors, errors, changes, changeCount: changes.sql + changes.vector + changes.otel, invalidCount: errorCount(errors, changes), rawInvalidCount: errorCount(allErrors, changes), invalidPillar }
}

export function useSystemStorageController() {
  const resource = useScopedResource({ scopeKey: "system:storage:config", load: getStorageConfig })
  const { reload: reloadResource } = resource
  const [saved, setSaved] = useState<StorageConfigResponse | null>(null)
  const [draft, setDraft] = useState<StorageDraft | null>(null)
  const [touched, setTouched] = useState<TouchedMap>({})
  const [submitted, setSubmitted] = useState<SubmittedMap>({})
  const [status, setStatus] = useState(INIT_STATUS)
  // Bumped on an explicit Refresh or a saved vector pillar only, so a SQL or OTel save never resets the composed cache policy draft.
  const [cacheReloadToken, setCacheReloadToken] = useState(0)
  const mountedRef = useRef(true), reloadSeqRef = useRef(0)
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false } }, [])

  const patchStatus = useCallback((patch: Partial<Status>) => setStatus((prev) => ({ ...prev, ...patch })), [])
  const { probes, invalidate, run } = useProbeRunner(mountedRef)
  const loaded = saved ?? (resource.status === "ready" ? resource.data : null)
  const view = deriveView(loaded, draft, touched, submitted), busy = status.saving || status.refreshing
  const allowPrivateEndpoints = loaded?.allow_private_endpoints ?? false

  const resetDraft = useCallback(() => { setDraft(null); setTouched({}); setSubmitted({}); invalidate(STORAGE_PILLARS) }, [invalidate])
  const touch = useCallback((pillar: StoragePillar, field: string) => setTouched((p) => (p[pillar]?.has(field) ? p : { ...p, [pillar]: new Set([...(p[pillar] ?? []), field]) })), [])
  const patch = <P extends StoragePillar>(pillar: P, change: Partial<StorageDraft[P]>) => {
    const base = view.current
    if (!base) return
    invalidate([pillar]); patchStatus({ notice: null, error: null })
    const keys = Object.keys(change)
    if (keys.some((k) => RESET_KEYS.has(k))) { setTouched((p) => ({ ...p, [pillar]: new Set() })); setSubmitted((p) => ({ ...p, [pillar]: false })) }
    else {
      const edited = keys.filter((k) => !SKIP_TOUCH.has(k) && !k.startsWith("clear_"))
      if (edited.length > 0) setTouched((p) => ({ ...p, [pillar]: new Set([...(p[pillar] ?? []), ...edited]) }))
    }
    setDraft((prev) => { const from = prev ?? base; return { ...from, [pillar]: { ...from[pillar], ...change } } })
  }
  const testConnection = (pillar: StoragePillar) => { if (view.current && !busy) { setSubmitted((p) => ({ ...p, [pillar]: true })); run(pillar, view.current, view.allErrors) } }

  const reload = useCallback(() => {
    const seq = ++reloadSeqRef.current
    resetDraft(); patchStatus({ conflict: false, error: null, notice: null, refreshing: true })
    const current = () => mountedRef.current && reloadSeqRef.current === seq
    void reloadResource().then(() => { if (current()) setSaved(null) }).finally(() => { if (current()) patchStatus({ refreshing: false }) })
  }, [patchStatus, reloadResource, resetDraft])
  const refresh = () => { reload(); setCacheReloadToken((prev) => prev + 1) }

  const ifMounted = (fn: () => void) => { if (mountedRef.current) fn() }
  const save = async () => {
    if (view.rawInvalidCount > 0) {
      setSubmitted((p) => ({ ...p, ...Object.fromEntries(STORAGE_PILLARS.filter((k) => view.changes[k] > 0).map((k) => [k, true])) }))
      return patchStatus({ error: "Fix the highlighted fields before saving" })
    }
    const update = pendingUpdate(busy, loaded, view)
    if (update === null) return
    patchStatus({ saving: true, conflict: false, error: null, notice: null })
    try {
      const updated = await updateStorageConfig(update)
      ifMounted(() => { setSaved(updated); resetDraft(); patchStatus({ notice: savedNotice(updated) }); if (update.vector !== undefined) setCacheReloadToken((prev) => prev + 1) })
    } catch (err) { ifMounted(() => patchStatus(saveError(err))) } finally { ifMounted(() => patchStatus({ saving: false })) }
  }
  const discard = () => { resetDraft(); patchStatus({ conflict: false, error: null, notice: null }) }

  return { resource, loaded, allowPrivateEndpoints, ...view, probes, ...status, busy, cacheReloadToken, patch, touch, testConnection, reload, refresh, save: () => void save(), discard }
}
export type SystemStorageController = ReturnType<typeof useSystemStorageController>
