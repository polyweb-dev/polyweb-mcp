/** Controller hook for `/system/storage`: revisioned load, save, reload, and conflict handling. */
import { useCallback, useEffect, useRef, useState } from "react"
import {
  STORAGE_PILLARS, getStorageConfig, updateStorageConfig,
  type StorageConfigResponse, type StorageConfigUpdate, type StoragePillar,
} from "@/domains/storage"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import { errorMessage } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import {
  buildStorageUpdate, draftFromConfig, pillarChanges, validateDraft,
  type StorageDraft, type StorageErrors,
} from "./storageForm"

export const STORAGE_CONFLICT_MESSAGE = "Storage settings changed since you opened this page"
const INIT_STATUS = { saving: false, refreshing: false, conflict: false, error: null as string | null, notice: null as string | null }
type Status = typeof INIT_STATUS
const NO_ERRORS: StorageErrors = { sql: {} }
const NO_CHANGES: Record<StoragePillar, number> = { sql: 0 }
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

function deriveView(loaded: StorageConfigResponse | null, draft: StorageDraft | null) {
  const baseline = loaded ? draftFromConfig(loaded) : null, current = draft ?? baseline
  if (!loaded || !baseline || !current) return { current: null, errors: NO_ERRORS, changes: NO_CHANGES, changeCount: 0, invalidCount: 0, invalidPillar: null }
  const errors = validateDraft(current), changes = pillarChanges(baseline, current)
  const invalidPillar = STORAGE_PILLARS.find((p) => changes[p] > 0 && Object.keys(errors[p]).length > 0) ?? null
  return { current, errors, changes, changeCount: changes.sql, invalidCount: errorCount(errors, changes), invalidPillar }
}

export function useSystemStorageController() {
  const resource = useScopedResource({ scopeKey: "system:storage:config", load: getStorageConfig })
  const { reload: reloadResource } = resource
  const [saved, setSaved] = useState<StorageConfigResponse | null>(null)
  const [draft, setDraft] = useState<StorageDraft | null>(null)
  const [status, setStatus] = useState(INIT_STATUS)
  const mountedRef = useRef(true), reloadSeqRef = useRef(0)
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false } }, [])

  const patchStatus = useCallback((patch: Partial<Status>) => setStatus((prev) => ({ ...prev, ...patch })), [])
  const resourceData = resource.status === "ready" ? resource.data : null
  const loaded = saved ?? resourceData
  const view = deriveView(loaded, draft)
  const busy = status.saving || status.refreshing

  const resetDraft = useCallback(() => { setDraft(null) }, [])
  const patch = <P extends StoragePillar>(pillar: P, change: Partial<StorageDraft[P]>) => {
    const base = view.current
    if (!base) return
    patchStatus({ notice: null, error: null })
    setDraft((prev) => { const from = prev ?? base; return { ...from, [pillar]: { ...from[pillar], ...change } } })
  }

  const reload = useCallback(() => {
    const seq = ++reloadSeqRef.current
    resetDraft(); patchStatus({ conflict: false, error: null, notice: null, refreshing: true })
    const current = () => mountedRef.current && reloadSeqRef.current === seq
    void reloadResource().then(() => { if (current()) setSaved(null) }).finally(() => { if (current()) patchStatus({ refreshing: false }) })
  }, [patchStatus, reloadResource, resetDraft])

  const ifMounted = (fn: () => void) => { if (mountedRef.current) fn() }
  const save = async () => {
    if (view.invalidCount > 0) return patchStatus({ error: "Fix the highlighted fields before saving" })
    const update = pendingUpdate(busy, loaded, view)
    if (update === null) return
    patchStatus({ saving: true, conflict: false, error: null, notice: null })
    try {
      const updated = await updateStorageConfig(update)
      ifMounted(() => { setSaved(updated); resetDraft(); patchStatus({ notice: savedNotice(updated) }) })
    } catch (err) { ifMounted(() => patchStatus(saveError(err))) } finally { ifMounted(() => patchStatus({ saving: false })) }
  }
  const discard = () => { resetDraft(); patchStatus({ conflict: false, error: null, notice: null }) }

  return { resource, loaded, ...view, ...status, busy, patch, reload, save: () => void save(), discard }
}
export type SystemStorageController = ReturnType<typeof useSystemStorageController>
