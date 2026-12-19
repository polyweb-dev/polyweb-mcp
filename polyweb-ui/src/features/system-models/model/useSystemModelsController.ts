/** Controller for `/system/models`: revisioned CAS saves, per-capability drafts, write-only keys, and clean reload. */
import { useCallback, useEffect, useRef, useState, type RefObject } from "react"
import { applyEnabled, draftFromBinding, getSystemModelsConfig, updateSystemModelsConfig, type ActiveCapability, type BindingDraft, type SystemModelsConfigResponse } from "@/domains/models"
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
  loaded: SystemModelsConfigResponse; view: ModelsView; edit: ModelsEditState
  mountedRef: RefObject<boolean>; savingRef: RefObject<boolean>
  patchStatus: (patch: Partial<Status>) => void; onSaved: (updated: SystemModelsConfigResponse) => void
}
async function submitSave(ctx: SaveContext): Promise<void> {
  ctx.savingRef.current = true
  ctx.patchStatus({ saving: true, conflict: false, error: null, notice: null })
  try {
    const updated = await updateSystemModelsConfig(buildModelsUpdate(ctx.loaded, ctx.view))
    if (ctx.mountedRef.current) { ctx.onSaved(updated); ctx.patchStatus({ notice: savedNotice(ctx.loaded, updated) }) }
  } catch (err) {
    if (ctx.mountedRef.current) ctx.patchStatus(saveFailure(err, typedKeys(ctx.edit)))
  } finally {
    ctx.savingRef.current = false
    if (ctx.mountedRef.current) ctx.patchStatus({ saving: false })
  }
}
function trySave(ctx: Omit<SaveContext, "loaded" | "view"> & { loaded: SystemModelsConfigResponse | null; view: ModelsView | null; busy: boolean }): void {
  if (!ctx.loaded || !ctx.view || ctx.busy || ctx.savingRef.current) return
  if (ctx.view.invalidCount > 0) return ctx.patchStatus({ error: "Fix the highlighted fields before saving" })
  if (ctx.view.changeCount > 0) void submitSave({ ...ctx, loaded: ctx.loaded, view: ctx.view })
}
function runReload(ctx: {
  mountedRef: RefObject<boolean>; savingRef: RefObject<boolean>; reloadSeqRef: RefObject<number>
  resetEdits: () => void; patchStatus: (p: Partial<Status>) => void
  reloadResource: () => Promise<SystemModelsConfigResponse | undefined>; clearSaved: () => void
}): void {
  if (ctx.savingRef.current) return
  const seq = ++ctx.reloadSeqRef.current
  ctx.resetEdits(); ctx.patchStatus({ refreshing: true, notice: null })
  void ctx.reloadResource()
    .then((fresh) => {
      if (ctx.mountedRef.current && ctx.reloadSeqRef.current === seq) {
        if (fresh !== undefined) ctx.clearSaved(); else ctx.patchStatus({ error: "Model settings could not be refreshed. Try again." })
      }
    })
    .finally(() => { if (ctx.mountedRef.current && ctx.reloadSeqRef.current === seq) ctx.patchStatus({ refreshing: false }) })
}

export function useSystemModelsController() {
  const resource = useScopedResource({ scopeKey: "system:models:config", load: getSystemModelsConfig })
  const { reload: reloadResource } = resource
  const [saved, setSaved] = useState<SystemModelsConfigResponse | null>(null)
  const [edit, setEdit] = useState<ModelsEditState>(CLEAN_MODELS_EDIT)
  const [status, setStatus] = useState<Status>(INIT_STATUS)
  const [generation, setGeneration] = useState(0)
  const mountedRef = useRef(true), savingRef = useRef(false), reloadSeqRef = useRef(0)
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false } }, [])
  const patchStatus = useCallback((patch: Partial<Status>) => setStatus((prev) => ({ ...prev, ...patch })), [])
  const loaded = saved ?? (resource.status === "ready" ? resource.data : null)
  const view = loaded === null ? null : deriveModelsView(loaded, edit)
  const busy = status.saving || status.refreshing
  const resetEdits = useCallback(() => { setEdit(CLEAN_MODELS_EDIT); setGeneration((prev) => prev + 1); patchStatus({ conflict: false, error: null }) }, [patchStatus])
  const mutate = (updater: (prev: ModelsEditState) => ModelsEditState) => { patchStatus({ notice: null, error: null }); setEdit(updater) }
  const setDraft = (cap: ActiveCapability, draft: BindingDraft) => mutate((prev) => ({ ...prev, drafts: { ...prev.drafts, [cap]: draft } }))
  const setEnabled = (cap: ActiveCapability, enabled: boolean) => {
    if (loaded) mutate((prev) => ({ ...prev, drafts: { ...prev.drafts, [cap]: applyEnabled(prev.drafts[cap] ?? draftFromBinding(loaded[cap]), enabled, loaded.presets, cap) } }))
  }
  const setAllowPrivate = (allow: boolean) => mutate((prev) => ({ ...prev, allowPrivate: allow }))
  const reload = useCallback(() => runReload({ mountedRef, savingRef, reloadSeqRef, resetEdits, patchStatus, reloadResource, clearSaved: () => setSaved(null) }), [patchStatus, reloadResource, resetEdits])
  const save = () => trySave({ loaded, view, edit, busy, mountedRef, savingRef, patchStatus, onSaved: (u) => { setSaved(u); resetEdits() } })
  return { resource, loaded, view, generation, ...status, busy, setDraft, setEnabled, setAllowPrivate, reload, save, discard: () => { resetEdits(); patchStatus({ notice: null }) } }
}
export type SystemModelsController = ReturnType<typeof useSystemModelsController>
