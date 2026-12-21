/** Controller for the project cache model overrides: revisioned saves, write-only keys, live probes, and page sync. */
import { useCallback, useEffect, useRef, useState, type RefObject } from "react"
import {
  getProjectCacheModels, humanizeCacheText, testProjectCacheModelConnection, updateProjectCacheModels,
  type CacheProbeState, type ProjectCacheModelOverrides, type ProjectCacheModelSlot, type ProjectCacheModelsResponse,
} from "@/domains/cache"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import { errorMessage } from "@/shared/api/http"
import { redactSecrets } from "@/shared/lib/redactSecrets"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import {
  EMPTY_MODEL_SECRETS, buildModelProbe, buildModelsUpdate, countModelChanges, draftSecrets, reconcileDraftSecrets, usesEndpoint, validateOverrides, type ModelFieldErrors, type ModelSecretDrafts,
} from "./projectCacheModelsForm"

export const MODELS_SAVED = "Cache model overrides saved"
export const MODELS_CONFLICT = "Project settings changed since you opened them"
export const MODELS_FORBIDDEN = "You do not have permission to change these overrides"
export const MODELS_INVALID = "Fix the highlighted fields before saving"

interface EditState { draft: ProjectCacheModelOverrides | null; secrets: ModelSecretDrafts }
const CLEAN_EDIT: EditState = { draft: null, secrets: EMPTY_MODEL_SECRETS }
type Status = { saving: boolean; conflict: boolean; error: string | null; notice: string | null }
const INIT_STATUS: Status = { saving: false, conflict: false, error: null, notice: null }
type ProbeMap = Partial<Record<ProjectCacheModelSlot, CacheProbeState>>

export interface ProjectCacheModelsOptions {
  accountId: string
  projectId: string
  /** Revision of the page settings; a newer one means another write moved the shared project revision. */
  settingsRevision: number | null
  canManageKeys: boolean
  /** A save moved the shared project revision from `from` to `to`. */
  onSaved: (from: number, to: number) => void
}

/** The later of the last save response and the last fetch; both carry the shared project revision. */
function newest(saved: ProjectCacheModelsResponse | null, fetched: ProjectCacheModelsResponse | null): ProjectCacheModelsResponse | null {
  if (saved === null || fetched === null) return saved ?? fetched
  return saved.revision > fetched.revision ? saved : fetched
}

function applySecret(prev: ModelSecretDrafts, slot: ProjectCacheModelSlot, change: { value?: string; clear?: boolean }): ModelSecretDrafts {
  if (change.clear !== undefined) return { values: change.clear ? { ...prev.values, [slot]: "" } : prev.values, clear: { ...prev.clear, [slot]: change.clear } }
  const value = change.value ?? ""
  return { values: { ...prev.values, [slot]: value }, clear: value ? { ...prev.clear, [slot]: false } : prev.clear }
}

function saveFailure(err: unknown, secrets: readonly string[]): Partial<Status> {
  if (isConflict(err)) return { conflict: true }
  if (isForbidden(err)) return { error: MODELS_FORBIDDEN }
  return { error: humanizeCacheText(redactSecrets(errorMessage(err, "Could not save cache model overrides"), secrets)) }
}

const redactProbe = (state: CacheProbeState, secrets: readonly string[]): CacheProbeState => {
  if (state.status === "error") return { status: "error", message: redactSecrets(state.message, secrets) }
  return state.status === "done" ? { status: "done", result: { ...state.result, detail: redactSecrets(state.result.detail, secrets) } } : state
}

function withoutSlots(prev: ProbeMap, slots: readonly ProjectCacheModelSlot[]): ProbeMap {
  if (!slots.some((slot) => prev[slot] !== undefined)) return prev
  const next = { ...prev }
  for (const slot of slots) delete next[slot]
  return next
}

function useModelProbes(mountedRef: RefObject<boolean>, projectId: string) {
  const [probes, setProbes] = useState<ProbeMap>({})
  const seqRef = useRef<Record<ProjectCacheModelSlot, number>>({ rerank: 0, classifier: 0 })
  const invalidate = useCallback((slots: readonly ProjectCacheModelSlot[]) => {
    for (const slot of slots) seqRef.current[slot] += 1
    setProbes((prev) => withoutSlots(prev, slots))
  }, [])
  const run = (slot: ProjectCacheModelSlot, ctx: { draft: ProjectCacheModelOverrides; secrets: ModelSecretDrafts; canManageKeys: boolean; urlError: string | undefined }) => {
    const seq = ++seqRef.current[slot], typed = draftSecrets(ctx.secrets)
    const apply = (next: CacheProbeState) => { if (mountedRef.current && seqRef.current[slot] === seq) setProbes((prev) => ({ ...prev, [slot]: redactProbe(next, typed) })) }
    if (ctx.urlError) return apply({ status: "error", message: ctx.urlError })
    apply({ status: "testing" })
    void testProjectCacheModelConnection(projectId, buildModelProbe(slot, ctx.draft, ctx.secrets, ctx.canManageKeys)).then(
      (result) => apply({ status: "done", result }),
      (err: unknown) => apply({ status: "error", message: errorMessage(err, "Connection probe failed") })
    )
  }
  return { probes, invalidate, run }
}

const SLOT_FIELDS: Record<ProjectCacheModelSlot, readonly (keyof ProjectCacheModelOverrides)[]> = {
  rerank: ["rerank_backend", "rerank_base_url", "rerank_model"], classifier: ["classifier_backend", "classifier_base_url", "classifier_model"],
}
const slotsOf = (patch: Partial<ProjectCacheModelOverrides>): ProjectCacheModelSlot[] =>
  (Object.keys(SLOT_FIELDS) as ProjectCacheModelSlot[]).filter((slot) => SLOT_FIELDS[slot].some((k) => k in patch))

function deriveView(loaded: ProjectCacheModelsResponse | null, edit: EditState, canManageKeys: boolean) {
  const noErrors: ModelFieldErrors = {}
  if (loaded === null) return { current: null, fieldErrors: noErrors, changeCount: 0, invalidCount: 0 }
  const current = edit.draft ?? loaded.config, fieldErrors = validateOverrides(current)
  return { current, fieldErrors, changeCount: countModelChanges(loaded.config, current, edit.secrets, canManageKeys), invalidCount: Object.keys(fieldErrors).length }
}

interface SaveModelArgs {
  projectId: string; scopeKey: string; loaded: ProjectCacheModelsResponse; current: ProjectCacheModelOverrides
  secrets: ModelSecretDrafts; canManageKeys: boolean; mountedRef: RefObject<boolean>
  onSaved: (from: number, to: number) => void; setSaved: (next: { scopeKey: string; data: ProjectCacheModelsResponse } | null) => void
  reset: () => void; patchStatus: (patch: Partial<Status>) => void
}

async function persistModelOverrides(args: SaveModelArgs): Promise<void> {
  const typed = draftSecrets(args.secrets)
  args.patchStatus({ saving: true, conflict: false, error: null, notice: null })
  try {
    const updated = await updateProjectCacheModels(
      args.projectId, buildModelsUpdate(args.loaded, args.current, args.secrets, args.canManageKeys)
    )
    if (!args.mountedRef.current) return
    args.setSaved({ scopeKey: args.scopeKey, data: updated }); args.reset(); args.patchStatus({ notice: MODELS_SAVED })
    args.onSaved(args.loaded.revision, updated.revision)
  } catch (err) {
    if (args.mountedRef.current) args.patchStatus(saveFailure(err, typed))
  } finally {
    if (args.mountedRef.current) args.patchStatus({ saving: false })
  }
}

export function useProjectCacheModelsController(options: ProjectCacheModelsOptions) {
  const { accountId, projectId, settingsRevision, canManageKeys, onSaved } = options
  const scopeKey = `${accountId}:${projectId}:cache-models`
  const resource = useScopedResource({ scopeKey, load: (signal) => getProjectCacheModels(projectId, signal) })
  const { reload: reloadResource } = resource
  const [saved, setSaved] = useState<{ scopeKey: string; data: ProjectCacheModelsResponse } | null>(null)
  const [edit, setEdit] = useState<EditState>(CLEAN_EDIT)
  const [status, setStatus] = useState<Status>(INIT_STATUS)
  const mountedRef = useRef(true)
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false } }, [])
  const { probes, invalidate, run } = useModelProbes(mountedRef, projectId)

  const fetched = resource.status === "ready" ? resource.data : null
  const loaded = newest(saved?.scopeKey === scopeKey ? saved.data : null, fetched)
  const view = deriveView(loaded, edit, canManageKeys)
  const patchStatus = useCallback((patch: Partial<Status>) => setStatus((prev) => ({ ...prev, ...patch })), [])

  // A page settings save or copy moved the shared revision past ours: refetch so the next save is not stale.
  const loadedRevision = loaded?.revision ?? null
  useEffect(() => {
    if (settingsRevision !== null && loadedRevision !== null && settingsRevision > loadedRevision) void reloadResource()
  }, [settingsRevision, loadedRevision, reloadResource])

  const reset = useCallback(() => {
    setEdit(CLEAN_EDIT); invalidate(["rerank", "classifier"]); patchStatus({ conflict: false, error: null })
  }, [invalidate, patchStatus])
  const mutate = (updater: (prev: EditState) => EditState) => { patchStatus({ notice: null, error: null }); setEdit(updater) }
  const patchConfig = (patch: Partial<ProjectCacheModelOverrides>) => {
    const base = view.current
    if (!base) return
    invalidate(slotsOf(patch))
    mutate((prev) => {
      const prevDraft = prev.draft ?? base
      const nextDraft = { ...prevDraft, ...patch }
      return { draft: nextDraft, secrets: reconcileDraftSecrets(prevDraft, nextDraft, prev.secrets) }
    })
  }
  const updateSecret = (slot: ProjectCacheModelSlot, change: { value?: string; clear?: boolean }) => {
    if (!canManageKeys) return
    invalidate([slot])
    mutate((prev) => ({ ...prev, secrets: applySecret(prev.secrets, slot, change) }))
  }
  const testConnection = (slot: ProjectCacheModelSlot) => {
    const draft = view.current
    if (!draft || status.saving || !usesEndpoint(draft, slot)) return
    run(slot, { draft, secrets: edit.secrets, canManageKeys, urlError: view.fieldErrors[`${slot}_base_url`] })
  }

  const save = async () => {
    if (view.invalidCount > 0) return patchStatus({ error: MODELS_INVALID })
    if (status.saving || loaded === null || view.current === null || view.changeCount === 0) return
    await persistModelOverrides({
      projectId, scopeKey, loaded, current: view.current, secrets: edit.secrets,
      canManageKeys, mountedRef, onSaved, setSaved, reset, patchStatus,
    })
  }
  const reload = () => {
    reset(); patchStatus({ notice: null })
    void reloadResource().then(() => { if (mountedRef.current) setSaved(null) })
  }

  return {
    resource, loaded, ...view, secrets: edit.secrets, probes, ...status, canManageKeys,
    patchConfig, updateSecret, testConnection, save: () => void save(), discard: () => { reset(); patchStatus({ notice: null }) }, reload,
  }
}
export type ProjectCacheModelsController = ReturnType<typeof useProjectCacheModelsController>
