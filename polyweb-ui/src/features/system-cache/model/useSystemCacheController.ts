/** Controller hook for `/system/cache`: revisioned CAS saves, atomic vault slots, and clean reload. */
import { useCallback, useState } from "react"
import { getSystemCacheConfig, updateSystemCacheConfig } from "@/domains/cache/api/systemCacheApi"
import type { CacheSystemConfigResponse, CacheVaultSlot, SystemCacheConfig } from "@/domains/cache/model/systemCacheTypes"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import { errorMessage } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import {
  EMPTY_SECRET_DRAFTS, buildSystemConfigUpdate, countConfigChanges,
  parseDimensions, validateDraftErrors, willResetVectorNamespace, type InfraErrorField, type SecretDrafts,
} from "./systemCacheForm"

export const CACHE_CONFLICT_MESSAGE = "Cache settings changed since you opened this page"
interface EditState { draft: SystemCacheConfig | null; dimensionsText: string | null; secrets: SecretDrafts }
const CLEAN_EDIT: EditState = { draft: null, dimensionsText: null, secrets: EMPTY_SECRET_DRAFTS }
const INIT_STATUS = { saving: false, refreshing: false, conflict: false, error: null as string | null, notice: null as string | null }

function applySecretUpdate(prev: SecretDrafts, slot: CacheVaultSlot, change: { value?: string; clear?: boolean }): SecretDrafts {
  if (change.clear !== undefined) {
    return { values: change.clear ? { ...prev.values, [slot]: "" } : prev.values, clear: { ...prev.clear, [slot]: change.clear } }
  }
  const value = change.value ?? ""
  return { values: { ...prev.values, [slot]: value }, clear: value.length > 0 ? { ...prev.clear, [slot]: false } : prev.clear }
}

function deriveView(loaded: CacheSystemConfigResponse | null, edit: EditState) {
  const emptyErrors: Partial<Record<InfraErrorField, string>> = {}
  if (loaded === null) return { current: null, fieldErrors: emptyErrors, changeCount: 0, invalidCount: 0, namespaceWarn: false, dimensionsText: "512" }
  const current = edit.draft ?? loaded.config
  const fieldErrors = validateDraftErrors(current, edit.dimensionsText)
  return {
    current, fieldErrors, changeCount: countConfigChanges(loaded.config, current, edit.secrets),
    invalidCount: Object.keys(fieldErrors).length, namespaceWarn: willResetVectorNamespace(loaded.config, current),
    dimensionsText: edit.dimensionsText ?? String(current.embedding_dimensions),
  }
}

const saveError = (err: unknown): Partial<typeof INIT_STATUS> =>
  isConflict(err)
    ? { conflict: true }
    : { error: isForbidden(err) ? "You do not have permission to change cache infrastructure" : errorMessage(err, "Could not save cache infrastructure") }

export function useSystemCacheController() {
  const resource = useScopedResource({ scopeKey: "system:cache:config", load: getSystemCacheConfig })
  const { reload: reloadResource } = resource
  const [saved, setSaved] = useState<CacheSystemConfigResponse | null>(null)
  const [edit, setEdit] = useState<EditState>(CLEAN_EDIT)
  const [generation, setGeneration] = useState(0)
  const [status, setStatus] = useState(INIT_STATUS)
  const patchStatus = useCallback((patch: Partial<typeof INIT_STATUS>) => setStatus((prev) => ({ ...prev, ...patch })), [])
  const loaded = saved ?? (resource.status === "ready" ? resource.data : null)
  const view = deriveView(loaded, edit)

  const resetForm = useCallback((clearNotice = false) => {
    setEdit(CLEAN_EDIT); patchStatus({ conflict: false, error: null, ...(clearNotice ? { notice: null } : {}) }); setGeneration((prev) => prev + 1)
  }, [patchStatus])
  const mutate = (updater: (prev: EditState) => EditState) => { patchStatus({ notice: null, error: null }); setEdit(updater) }
  const patchConfig = (patch: Partial<SystemCacheConfig>) => {
    const base = view.current
    if (base) mutate((prev) => ({ ...prev, draft: { ...(prev.draft ?? base), ...patch } }))
  }
  const setDimensionsText = (text: string) => {
    const base = view.current
    if (!base) return
    const parsed = parseDimensions(text)
    mutate((prev) => ({ ...prev, dimensionsText: text, draft: parsed === null ? prev.draft : { ...(prev.draft ?? base), embedding_dimensions: parsed } }))
  }
  const updateSecret = (slot: CacheVaultSlot, change: { value?: string; clear?: boolean }) =>
    mutate((prev) => ({ ...prev, secrets: applySecretUpdate(prev.secrets, slot, change) }))
  const reload = useCallback(() => {
    setSaved(null); resetForm(true); patchStatus({ refreshing: true })
    void reloadResource().then((fresh) => { if (fresh !== undefined) setGeneration((prev) => prev + 1) }).finally(() => patchStatus({ refreshing: false }))
  }, [patchStatus, reloadResource, resetForm])

  const save = async () => {
    if (view.invalidCount > 0) return patchStatus({ error: "Fix the highlighted fields before saving" })
    if (status.saving || !loaded || !view.current || view.changeCount === 0) return
    patchStatus({ saving: true, error: null, notice: null })
    try {
      const updated = await updateSystemCacheConfig(buildSystemConfigUpdate(loaded, view.current, edit.secrets))
      setSaved(updated); resetForm()
      patchStatus({ notice: updated.namespace_reset_notice ? "Cache infrastructure saved. A new vector namespace is active for the updated embedding model" : "Cache infrastructure saved" })
    } catch (err) { patchStatus(saveError(err)) } finally { patchStatus({ saving: false }) }
  }
  return {
    resource, loaded, ...view, secrets: edit.secrets, generation, ...status,
    patchConfig, setDimensionsText, updateSecret, reload, save: () => void save(), discard: () => resetForm(true),
  }
}
export type SystemCacheController = ReturnType<typeof useSystemCacheController>
