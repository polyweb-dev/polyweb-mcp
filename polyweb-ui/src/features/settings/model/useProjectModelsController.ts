/** Controller for project model overrides: shared-revision CAS saves, write-only keys, preset catalog, and page sync. */
import { useCallback, useEffect, useRef, useState, type RefObject } from "react"
import {
  getProjectModelsConfig, getSystemModelsConfig, updateProjectModelsConfig, type BindingDraft, type BindingErrors, type ModelProviderPreset, type ProjectModelsConfig,
} from "@/domains/models"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import { errorMessage } from "@/shared/api/http"
import { redactSecrets } from "@/shared/lib/redactSecrets"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import {
  CUSTOM_ENDPOINT_PRESET, PROJECT_MODEL_CAPABILITIES, buildProjectModelsUpdate, currentOverride, overrideChanges, overrideErrors, switchMode, typedOverrideKeys,
  type OverrideDraft, type OverrideEdits, type OverrideMode, type ProjectModelCapability,
} from "./projectModelsForm"

export const MODELS_SAVED = "Model overrides saved"
export const MODELS_CONFLICT = "Project settings changed since you opened them"
export const MODELS_FORBIDDEN = "You do not have permission to change these overrides"
export const MODELS_INVALID = "Fix the highlighted fields before saving"

type Status = { saving: boolean; conflict: boolean; error: string | null; notice: string | null }
const INIT_STATUS: Status = { saving: false, conflict: false, error: null, notice: null }

export interface ProjectModelsOptions {
  accountId: string
  projectId: string
  /** Revision of the page settings; a newer one means another write moved the shared project revision. */
  settingsRevision: number | null
  canWrite: boolean
  canManageKeys: boolean
  /** The caller may read the system preset catalog (`system.settings.read`); otherwise only a custom endpoint is offered. */
  canReadPresets: boolean
  /** A save moved the shared project revision from `from` to `to`. */
  onSaved: (from: number, to: number) => void
}

/** The later of the last save response and the last fetch; both carry the shared project revision. */
function newest(saved: ProjectModelsConfig | null, fetched: ProjectModelsConfig | null): ProjectModelsConfig | null {
  if (saved === null || fetched === null) return saved ?? fetched
  return saved.revision > fetched.revision ? saved : fetched
}

function saveFailure(err: unknown, keys: readonly string[]): Partial<Status> {
  if (isConflict(err)) return { conflict: true }
  if (isForbidden(err)) return { error: MODELS_FORBIDDEN }
  return { error: redactSecrets(errorMessage(err, "Could not save model overrides"), keys) }
}

function deriveView(loaded: ProjectModelsConfig | null, edits: OverrideEdits) {
  if (loaded === null) return { overrides: null, errors: null, changeCount: 0, invalidCount: 0 }
  const pick = <T>(fn: (cap: ProjectModelCapability) => T): Record<ProjectModelCapability, T> => ({ rerank: fn("rerank"), decisions: fn("decisions") })
  const overrides = pick((cap) => currentOverride(loaded, edits, cap))
  const errors = pick<BindingErrors>((cap) => overrideErrors(overrides[cap], cap))
  return {
    overrides, errors,
    changeCount: PROJECT_MODEL_CAPABILITIES.reduce((sum, cap) => sum + overrideChanges(loaded, overrides[cap], cap), 0),
    invalidCount: PROJECT_MODEL_CAPABILITIES.reduce((sum, cap) => sum + Object.keys(errors[cap]).length, 0),
  }
}

interface SaveArgs {
  projectId: string; scopeKey: string; loaded: ProjectModelsConfig; overrides: Record<ProjectModelCapability, OverrideDraft>; edits: OverrideEdits
  mountedRef: RefObject<boolean>; savingRef: RefObject<boolean>; reloadSeqRef: RefObject<number>
  onSaved: (from: number, to: number) => void; setSaved: (next: { scopeKey: string; data: ProjectModelsConfig }) => void
  reset: () => void; patchStatus: (patch: Partial<Status>) => void
}
async function persist(args: SaveArgs): Promise<void> {
  args.savingRef.current = true
  args.reloadSeqRef.current += 1
  args.patchStatus({ saving: true, conflict: false, error: null, notice: null })
  try {
    const updated = await updateProjectModelsConfig(args.projectId, buildProjectModelsUpdate(args.loaded, args.overrides))
    if (!args.mountedRef.current) return
    args.setSaved({ scopeKey: args.scopeKey, data: updated }); args.reset(); args.patchStatus({ notice: MODELS_SAVED })
    args.onSaved(args.loaded.revision, updated.revision)
  } catch (err) {
    if (args.mountedRef.current) args.patchStatus(saveFailure(err, typedOverrideKeys(args.edits)))
  } finally {
    args.savingRef.current = false
    if (args.mountedRef.current) args.patchStatus({ saving: false })
  }
}

/** Provider presets come from the system catalog; a caller without system access still gets a custom endpoint. */
function usePresets(accountId: string, enabled: boolean): readonly ModelProviderPreset[] {
  const catalog = useScopedResource({ scopeKey: `${accountId}:models:presets`, load: getSystemModelsConfig, enabled })
  return catalog.status === "ready" && catalog.data.presets.length > 0 ? catalog.data.presets : [CUSTOM_ENDPOINT_PRESET]
}

function runReload(args: {
  mountedRef: RefObject<boolean>; savingRef: RefObject<boolean>; reloadSeqRef: RefObject<number>
  reset: () => void; patchStatus: (patch: Partial<Status>) => void
  reloadResource: () => Promise<ProjectModelsConfig | undefined>; clearSaved: () => void
}): void {
  if (args.savingRef.current) return
  const seq = ++args.reloadSeqRef.current
  args.reset(); args.patchStatus({ notice: null })
  void args.reloadResource().then((fresh) => { if (args.mountedRef.current && args.reloadSeqRef.current === seq && fresh !== undefined) args.clearSaved() })
}
function tryPersist(args: Omit<SaveArgs, "loaded" | "overrides"> & {
  invalidCount: number; changeCount: number; saving: boolean
  loaded: ProjectModelsConfig | null; overrides: Record<ProjectModelCapability, OverrideDraft> | null
}): void {
  if (args.invalidCount > 0) return args.patchStatus({ error: MODELS_INVALID })
  if (args.saving || args.savingRef.current || args.loaded === null || args.overrides === null || args.changeCount === 0) return
  void persist({ ...args, loaded: args.loaded, overrides: args.overrides })
}

export function useProjectModelsController(options: ProjectModelsOptions) {
  const { accountId, projectId, settingsRevision, canWrite, canManageKeys, canReadPresets, onSaved } = options
  const scopeKey = `${accountId}:${projectId}:models`
  const resource = useScopedResource({ scopeKey, load: (signal) => getProjectModelsConfig(projectId, signal) })
  const { reload: reloadResource } = resource
  const presets = usePresets(accountId, canWrite && canReadPresets)
  const [saved, setSaved] = useState<{ scopeKey: string; data: ProjectModelsConfig } | null>(null)
  const [edits, setEdits] = useState<OverrideEdits>({})
  const [status, setStatus] = useState<Status>(INIT_STATUS)
  const [generation, setGeneration] = useState(0)
  const mountedRef = useRef(true), savingRef = useRef(false), reloadSeqRef = useRef(0)
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false } }, [])

  const loaded = newest(saved?.scopeKey === scopeKey ? saved.data : null, resource.status === "ready" ? resource.data : null)
  const view = deriveView(loaded, edits)
  const patchStatus = useCallback((patch: Partial<Status>) => setStatus((prev) => ({ ...prev, ...patch })), [])

  // A page settings save or copy moved the shared revision past ours: refetch so the next save is not stale.
  const loadedRevision = loaded?.revision ?? null
  useEffect(() => {
    if (settingsRevision !== null && loadedRevision !== null && settingsRevision > loadedRevision) void reloadResource()
  }, [settingsRevision, loadedRevision, reloadResource])

  const reset = useCallback(() => { setEdits({}); setGeneration((prev) => prev + 1); patchStatus({ conflict: false, error: null }) }, [patchStatus])
  const mutate = (cap: ProjectModelCapability, next: OverrideDraft) => { patchStatus({ notice: null, error: null }); setEdits((prev) => ({ ...prev, [cap]: next })) }
  const setMode = (cap: ProjectModelCapability, mode: OverrideMode) => {
    if (loaded && view.overrides) mutate(cap, switchMode({ current: view.overrides[cap], mode, loaded, cap, presets }))
  }
  const setBinding = (cap: ProjectModelCapability, binding: BindingDraft) => {
    if (view.overrides) mutate(cap, { ...view.overrides[cap], binding })
  }
  const save = () => tryPersist({
    invalidCount: view.invalidCount, changeCount: view.changeCount, saving: status.saving, loaded, overrides: view.overrides,
    projectId, scopeKey, edits, mountedRef, savingRef, reloadSeqRef, onSaved, setSaved, reset, patchStatus,
  })
  const reload = () => runReload({ mountedRef, savingRef, reloadSeqRef, reset, patchStatus, reloadResource, clearSaved: () => setSaved(null) })
  return {
    resource, loaded, ...view, presets, generation, ...status, canWrite, canManageKeys,
    setMode, setBinding, save, reload, discard: () => { reset(); patchStatus({ notice: null }) },
  }
}
export type ProjectModelsController = ReturnType<typeof useProjectModelsController>
