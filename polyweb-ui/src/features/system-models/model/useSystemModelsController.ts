/** Controller for `/system/models`: revisioned CAS saves, per-capability drafts, write-only keys, and clean reload. */
import { useCallback, useEffect, useRef, useState, type RefObject } from "react"
import {
  applyEnabled, getSystemModelsConfig, updateSystemModelsConfig, type ActiveCapability, type BindingDraft, type SystemModelsConfigResponse,
} from "@/domains/models"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import { errorMessage } from "@/shared/api/http"
import { redactSecrets } from "@/shared/lib/redactSecrets"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { CLEAN_MODELS_EDIT, buildModelsUpdate, deriveModelsView, typedKeys, type ModelsEditState, type ModelsView } from "./systemModelsForm"

export const MODELS_CONFLICT_MESSAGE = "Model settings changed since you opened this page"
const INIT_STATUS = { saving: false, refreshing: false, conflict: false, error: null as string | null, notice: null as string | null }
type Status = typeof INIT_STATUS

function saveFailure(err: unknown, keys: readonly string[]): Partial<Status> {
  if (isConflict(err)) return { conflict: true }
  if (isForbidden(err)) return { error: "You do not have permission to change model settings" }
  return { error: redactSecrets(errorMessage(err, "Could not save model settings"), keys) }
}

const savedNotice = (before: SystemModelsConfigResponse, after: SystemModelsConfigResponse): string =>
  before.embedding_fingerprint !== after.embedding_fingerprint && after.embedding_fingerprint !== null
    ? "Model settings saved. A new vector namespace is active for the updated embedding model"
    : "Model settings saved"

interface SaveContext {
  loaded: SystemModelsConfigResponse; view: ModelsView; edit: ModelsEditState; mountedRef: RefObject<boolean>
  patchStatus: (patch: Partial<Status>) => void; onSaved: (updated: SystemModelsConfigResponse) => void
}
async function submitSave(ctx: SaveContext): Promise<void> {
  ctx.patchStatus({ saving: true, conflict: false, error: null, notice: null })
  try {
    const updated = await updateSystemModelsConfig(buildModelsUpdate(ctx.loaded, ctx.view))
    if (ctx.mountedRef.current) { ctx.onSaved(updated); ctx.patchStatus({ notice: savedNotice(ctx.loaded, updated) }) }
  } catch (err) {
    if (ctx.mountedRef.current) ctx.patchStatus(saveFailure(err, typedKeys(ctx.edit)))
  } finally {
    if (ctx.mountedRef.current) ctx.patchStatus({ saving: false })
  }
}

export function useSystemModelsController() {
  const resource = useScopedResource({ scopeKey: "system:models:config", load: getSystemModelsConfig })
  const { reload: reloadResource } = resource
  const [saved, setSaved] = useState<SystemModelsConfigResponse | null>(null)
  const [edit, setEdit] = useState<ModelsEditState>(CLEAN_MODELS_EDIT)
  const [status, setStatus] = useState<Status>(INIT_STATUS)
  const [generation, setGeneration] = useState(0)
  const mountedRef = useRef(true)
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false } }, [])

  const patchStatus = useCallback((patch: Partial<Status>) => setStatus((prev) => ({ ...prev, ...patch })), [])
  const loaded = saved ?? (resource.status === "ready" ? resource.data : null)
  const view = loaded === null ? null : deriveModelsView(loaded, edit)
  const busy = status.saving || status.refreshing

  const resetEdits = useCallback(() => { setEdit(CLEAN_MODELS_EDIT); setGeneration((prev) => prev + 1); patchStatus({ conflict: false, error: null }) }, [patchStatus])
  const mutate = (updater: (prev: ModelsEditState) => ModelsEditState) => { patchStatus({ notice: null, error: null }); setEdit(updater) }
  const setDraft = (cap: ActiveCapability, draft: BindingDraft) => mutate((prev) => ({ ...prev, drafts: { ...prev.drafts, [cap]: draft } }))
  const setEnabled = (cap: ActiveCapability, enabled: boolean) => {
    if (loaded && view) setDraft(cap, applyEnabled(view.drafts[cap], enabled, loaded.presets, cap))
  }
  const setAllowPrivate = (allow: boolean) => mutate((prev) => ({ ...prev, allowPrivate: allow }))

  const reload = useCallback(() => {
    resetEdits(); patchStatus({ refreshing: true, notice: null })
    void reloadResource().then(() => { if (mountedRef.current) setSaved(null) }).finally(() => { if (mountedRef.current) patchStatus({ refreshing: false }) })
  }, [patchStatus, reloadResource, resetEdits])

  const save = () => {
    if (!loaded || !view || busy) return
    if (view.invalidCount > 0) return patchStatus({ error: "Fix the highlighted fields before saving" })
    if (view.changeCount === 0) return
    void submitSave({ loaded, view, edit, mountedRef, patchStatus, onSaved: (updated) => { setSaved(updated); resetEdits() } })
  }

  return {
    resource, loaded, view, generation, ...status, busy,
    setDraft, setEnabled, setAllowPrivate, reload, save, discard: () => { resetEdits(); patchStatus({ notice: null }) },
  }
}
export type SystemModelsController = ReturnType<typeof useSystemModelsController>
