/** Controller hook for `/system/storage`: one revisioned save across three pillars, write-only vault slots, and live probes. */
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
  type StorageDraft, type StorageErrors,
} from "./storageForm"

export const STORAGE_CONFLICT_MESSAGE = "Storage settings changed since you opened this page"
const INIT_STATUS = { saving: false, refreshing: false, conflict: false, error: null as string | null, notice: null as string | null }
type Status = typeof INIT_STATUS
type ProbeMap = Partial<Record<StoragePillar, StorageProbeState>>
const NO_ERRORS: StorageErrors = { sql: {}, vector: {}, otel: {} }
const NO_CHANGES: Record<StoragePillar, number> = { sql: 0, vector: 0, otel: 0 }
const errorCount = (errors: StorageErrors, changes: Record<StoragePillar, number>): number =>
  STORAGE_PILLARS.filter((p) => changes[p] > 0).reduce((sum, p) => sum + Object.keys(errors[p]).length, 0)

const saveError = (err: unknown): Partial<Status> =>
  isConflict(err) ? { conflict: true } : { error: isForbidden(err) ? "You do not have permission to change storage settings" : errorMessage(err, "Could not save storage settings") }
type View = ReturnType<typeof deriveView>
/** The update to send, or `null` while busy, unloaded, or unchanged. */
function pendingUpdate(busy: boolean, loaded: StorageConfigResponse | null, view: View): StorageConfigUpdate | null {
  if (busy || loaded === null || view.current === null || view.changeCount === 0) return null
  return buildStorageUpdate(loaded.revision, view.current, view.changes)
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
  const run = (pillar: StoragePillar, draft: StorageDraft, errors: StorageErrors) => {
    const seq = ++seqRef.current[pillar]
    const set = (state: StorageProbeState) => setProbes((prev) => ({ ...prev, [pillar]: state }))
    if (Object.keys(errors[pillar]).length > 0) return set({ status: "error", message: "Fix the highlighted fields before testing" })
    set({ status: "testing" })
    const apply = (state: StorageProbeState) => { if (mountedRef.current && seqRef.current[pillar] === seq) set(state) }
    void testStorageConnection(buildProbeRequest(pillar, draft)).then(
      (result) => apply({ status: "done", result }),
      (err: unknown) => apply({ status: "error", message: errorMessage(err, "Connection test failed") }),
    )
  }
  return { probes, invalidate, run }
}

function deriveView(loaded: StorageConfigResponse | null, draft: StorageDraft | null) {
  const baseline = loaded ? draftFromConfig(loaded) : null, current = draft ?? baseline
  if (!loaded || !baseline || !current) return { current: null, errors: NO_ERRORS, changes: NO_CHANGES, changeCount: 0, invalidCount: 0, invalidPillar: null }
  const errors = validateDraft(current, loaded.vector.available_engines), changes = pillarChanges(baseline, current)
  const invalidPillar = STORAGE_PILLARS.find((p) => changes[p] > 0 && Object.keys(errors[p]).length > 0) ?? null
  return { current, errors, changes, changeCount: changes.sql + changes.vector + changes.otel, invalidCount: errorCount(errors, changes), invalidPillar }
}

export function useSystemStorageController() {
  const resource = useScopedResource({ scopeKey: "system:storage:config", load: getStorageConfig })
  const { reload: reloadResource } = resource
  const [saved, setSaved] = useState<StorageConfigResponse | null>(null)
  const [draft, setDraft] = useState<StorageDraft | null>(null)
  const [status, setStatus] = useState(INIT_STATUS)
  // Bumped on an explicit Refresh or a saved vector pillar only, so a SQL or OTel save never resets the composed cache policy draft.
  const [cacheReloadToken, setCacheReloadToken] = useState(0)
  const mountedRef = useRef(true), reloadSeqRef = useRef(0)
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false } }, [])

  const patchStatus = useCallback((patch: Partial<Status>) => setStatus((prev) => ({ ...prev, ...patch })), [])
  const { probes, invalidate, run } = useProbeRunner(mountedRef)
  const resourceData = resource.status === "ready" ? resource.data : null
  const loaded = saved ?? resourceData
  const view = deriveView(loaded, draft)
  const busy = status.saving || status.refreshing

  const resetDraft = useCallback(() => { setDraft(null); invalidate(STORAGE_PILLARS) }, [invalidate])
  const patch = <P extends StoragePillar>(pillar: P, change: Partial<StorageDraft[P]>) => {
    const base = view.current
    if (!base) return
    invalidate([pillar]); patchStatus({ notice: null, error: null })
    setDraft((prev) => { const from = prev ?? base; return { ...from, [pillar]: { ...from[pillar], ...change } } })
  }
  const testConnection = (pillar: StoragePillar) => { if (view.current && !busy) run(pillar, view.current, view.errors) }

  const reload = useCallback(() => {
    const seq = ++reloadSeqRef.current
    resetDraft(); patchStatus({ conflict: false, error: null, notice: null, refreshing: true })
    const current = () => mountedRef.current && reloadSeqRef.current === seq
    void reloadResource().then(() => { if (current()) setSaved(null) }).finally(() => { if (current()) patchStatus({ refreshing: false }) })
  }, [patchStatus, reloadResource, resetDraft])
  const refresh = () => { reload(); setCacheReloadToken((prev) => prev + 1) }

  const ifMounted = (fn: () => void) => { if (mountedRef.current) fn() }
  const save = async () => {
    if (view.invalidCount > 0) return patchStatus({ error: "Fix the highlighted fields before saving" })
    const update = pendingUpdate(busy, loaded, view)
    if (update === null) return
    patchStatus({ saving: true, conflict: false, error: null, notice: null })
    try {
      const updated = await updateStorageConfig(update)
      ifMounted(() => { setSaved(updated); resetDraft(); patchStatus({ notice: savedNotice(updated) }); if (update.vector !== undefined) setCacheReloadToken((prev) => prev + 1) })
    } catch (err) { ifMounted(() => patchStatus(saveError(err))) } finally { ifMounted(() => patchStatus({ saving: false })) }
  }
  const discard = () => { resetDraft(); patchStatus({ conflict: false, error: null, notice: null }) }

  return { resource, loaded, ...view, probes, ...status, busy, cacheReloadToken, patch, testConnection, reload, refresh, save: () => void save(), discard }
}
export type SystemStorageController = ReturnType<typeof useSystemStorageController>
