/** Controller hook for the system cache config behind `/system/models` and the Storage retrieval policy: revisioned CAS saves, vault slots, live probes, and clean reload. */
import { useCallback, useEffect, useRef, useState, type RefObject } from "react"
import {
  getSystemCacheConfig, humanizeCacheText, testSystemCacheConnection, updateSystemCacheConfig,
  type CacheProbeState, type CacheSystemConfigResponse, type CacheVaultSlot, type SystemCacheConfig,
} from "@/domains/cache"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import { errorMessage } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import {
  ADVANCED_NUMERIC_KEYS, EMPTY_SECRET_DRAFTS, MODEL_TEST_TARGETS, buildProbeRequest, buildSystemConfigUpdate, countConfigChanges,
  parseNumericField, probeTargetsForPatch, resolveNumericTexts, targetProbeError, validateDraftErrors, willResetVectorNamespace,
  type InfraErrorField, type ModelTestTarget, type ModelVaultSlot, type NumericFieldKey, type SecretDrafts,
} from "./systemCacheForm"

export const CACHE_CONFLICT_MESSAGE = "Cache settings changed since you opened this page"
interface EditState { draft: SystemCacheConfig | null; numericTexts: Partial<Record<NumericFieldKey, string>>; secrets: SecretDrafts }
const CLEAN_EDIT: EditState = { draft: null, numericTexts: {}, secrets: EMPTY_SECRET_DRAFTS }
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
  if (loaded === null) return { current: null, fieldErrors: emptyErrors, changeCount: 0, invalidCount: 0, namespaceWarn: false, hasAdvancedError: false, numericTexts: resolveNumericTexts(null, {}) }
  const current = edit.draft ?? loaded.config
  const fieldErrors = validateDraftErrors(current, edit.numericTexts)
  return {
    current, fieldErrors, changeCount: countConfigChanges(loaded.config, current, edit.secrets),
    invalidCount: Object.keys(fieldErrors).length, namespaceWarn: willResetVectorNamespace(loaded.config, current),
    hasAdvancedError: ADVANCED_NUMERIC_KEYS.some((k) => fieldErrors[k] !== undefined), numericTexts: resolveNumericTexts(current, edit.numericTexts),
  }
}

const saveError = (err: unknown): Partial<typeof INIT_STATUS> =>
  isConflict(err)
    ? { conflict: true }
    : { error: isForbidden(err) ? "You do not have permission to change cache infrastructure" : humanizeCacheText(errorMessage(err, "Could not save cache infrastructure")) }

const savedNotice = (savedLabel: string, reset: boolean): string => (reset ? `${savedLabel}. A new vector namespace is active for the updated embedding model` : savedLabel)
type ProbeMap = Partial<Record<ModelTestTarget, CacheProbeState>>
const resolveLoaded = (saved: CacheSystemConfigResponse | null, res: { status: string; data?: CacheSystemConfigResponse }) => saved ?? (res.status === "ready" ? (res.data ?? null) : null)
function applyNumericText(prev: EditState, base: SystemCacheConfig, key: NumericFieldKey, text: string): EditState {
  const parsed = parseNumericField(key, text)
  return { ...prev, numericTexts: { ...prev.numericTexts, [key]: text }, draft: parsed === null ? prev.draft : { ...(prev.draft ?? base), [key]: parsed } }
}
function removeProbeTargets(prev: ProbeMap, targets: readonly ModelTestTarget[]): ProbeMap {
  if (!targets.some((t) => prev[t] !== undefined)) return prev
  const next = { ...prev }; for (const t of targets) delete next[t]; return next
}
function useProbeRunner(mountedRef: RefObject<boolean>) {
  const [probes, setProbes] = useState<ProbeMap>({})
  const seqRef = useRef<Record<ModelTestTarget, number>>({ embedding: 0, rerank: 0, classifier: 0 })
  const invalidateProbes = useCallback((targets: readonly ModelTestTarget[]) => {
    for (const t of targets) seqRef.current[t] += 1
    if (targets.length > 0) setProbes((prev) => removeProbeTargets(prev, targets))
  }, [])
  const runProbe = (ctx: { target: ModelTestTarget; config: SystemCacheConfig | null; fieldErrors: Partial<Record<InfraErrorField, string>>; secrets: SecretDrafts; busy: boolean }) => {
    if (!ctx.config || ctx.busy) return
    const seq = ++seqRef.current[ctx.target], validationErr = targetProbeError(ctx.target, ctx.fieldErrors)
    if (validationErr !== null) return setProbes((prev) => ({ ...prev, [ctx.target]: { status: "error", message: validationErr } }))
    setProbes((prev) => ({ ...prev, [ctx.target]: { status: "testing" } }))
    const apply = (next: CacheProbeState) => { if (mountedRef.current && seqRef.current[ctx.target] === seq) setProbes((prev) => ({ ...prev, [ctx.target]: next })) }
    void testSystemCacheConnection(buildProbeRequest(ctx.target, ctx.config, ctx.secrets)).then((result) => apply({ status: "done", result }), (err: unknown) => apply({ status: "error", message: errorMessage(err, "Connection probe failed") }))
  }
  return { probes, invalidateProbes, runProbe }
}
function runConfigReload(seq: number, reloadResource: () => Promise<CacheSystemConfigResponse | undefined>, ctx: { mountedRef: RefObject<boolean>; reloadSeqRef: RefObject<number>; onCleared: () => void; onBumped: () => void; onDone: () => void }) {
  void reloadResource().then((fresh) => {
    if (ctx.mountedRef.current && ctx.reloadSeqRef.current === seq) { ctx.onCleared(); if (fresh !== undefined) ctx.onBumped() }
  }).finally(() => { if (ctx.mountedRef.current && ctx.reloadSeqRef.current === seq) ctx.onDone() })
}
function resolveSaveInput(loaded: CacheSystemConfigResponse | null, view: ReturnType<typeof deriveView>, busy: boolean) {
  if (view.invalidCount > 0) return "invalid" as const
  if (busy || !loaded || !view.current || view.changeCount === 0) return null
  return { loaded, current: view.current }
}
async function submitConfigSave(ctx: { loaded: CacheSystemConfigResponse | null; view: ReturnType<typeof deriveView>; secrets: SecretDrafts; busy: boolean; mountedRef: RefObject<boolean>; onSaved: (u: CacheSystemConfigResponse) => void; patchStatus: (p: Partial<typeof INIT_STATUS>) => void }) {
  const ready = resolveSaveInput(ctx.loaded, ctx.view, ctx.busy)
  if (ready === "invalid") return ctx.patchStatus({ error: "Fix the highlighted fields before saving" })
  if (ready === null) return
  ctx.patchStatus({ saving: true, conflict: false, error: null, notice: null })
  try {
    const updated = await updateSystemCacheConfig(buildSystemConfigUpdate(ready.loaded, ready.current, ctx.secrets))
    if (ctx.mountedRef.current) ctx.onSaved(updated)
  } catch (err) { if (ctx.mountedRef.current) ctx.patchStatus(saveError(err)) } finally { if (ctx.mountedRef.current) ctx.patchStatus({ saving: false }) }
}

/** `savedLabel` names what the surface saves, such as "Model settings saved" on Models or "Cache policy saved" on Storage. */
export function useSystemCacheController(savedLabel: string) {
  const resource = useScopedResource({ scopeKey: "system:cache:config", load: getSystemCacheConfig })
  const { reload: reloadResource } = resource
  const [saved, setSaved] = useState<CacheSystemConfigResponse | null>(null)
  const [edit, setEdit] = useState<EditState>(CLEAN_EDIT)
  const [generation, setGeneration] = useState(0), [refreshGen, setRefreshGen] = useState(0)
  const [status, setStatus] = useState(INIT_STATUS)
  const mountedRef = useRef(true), reloadSeqRef = useRef(0)
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false } }, [])

  const patchStatus = useCallback((patch: Partial<typeof INIT_STATUS>) => setStatus((prev) => ({ ...prev, ...patch })), [])
  const { probes, invalidateProbes, runProbe } = useProbeRunner(mountedRef)
  const loaded = resolveLoaded(saved, resource)
  const view = deriveView(loaded, edit)
  const busy = status.saving || status.refreshing

  const resetForm = useCallback((clearNotice = false) => {
    setEdit(CLEAN_EDIT); invalidateProbes(MODEL_TEST_TARGETS); patchStatus({ conflict: false, error: null, ...(clearNotice ? { notice: null } : {}) }); setGeneration((prev) => prev + 1)
  }, [invalidateProbes, patchStatus])
  const mutate = (updater: (prev: EditState) => EditState) => { patchStatus({ notice: null, error: null }); setEdit(updater) }
  const patchConfig = (patch: Partial<SystemCacheConfig>) => {
    const base = view.current
    if (!base) return
    invalidateProbes(probeTargetsForPatch(patch))
    // A patched numeric field (a preset's dimensions) replaces any stale typed text for it.
    mutate((prev) => ({ ...prev, numericTexts: Object.fromEntries(Object.entries(prev.numericTexts).filter(([k]) => !(k in patch))), draft: { ...(prev.draft ?? base), ...patch } }))
  }
  const setNumericText = (key: NumericFieldKey, text: string) => {
    const base = view.current
    if (!base) return
    if (key === "embedding_dimensions") invalidateProbes(["embedding"])
    mutate((prev) => applyNumericText(prev, base, key, text))
  }
  const updateSecret = (slot: ModelVaultSlot, change: { value?: string; clear?: boolean }) => {
    invalidateProbes([slot])
    mutate((prev) => ({ ...prev, secrets: applySecretUpdate(prev.secrets, slot, change) }))
  }

  const testConnection = (target: ModelTestTarget) =>
    runProbe({ target, config: view.current, fieldErrors: view.fieldErrors, secrets: edit.secrets, busy })

  const reload = useCallback(() => {
    const seq = ++reloadSeqRef.current
    resetForm(true); setRefreshGen((prev) => prev + 1); patchStatus({ refreshing: true })
    runConfigReload(seq, reloadResource, { mountedRef, reloadSeqRef, onCleared: () => setSaved(null), onBumped: () => setGeneration((prev) => prev + 1), onDone: () => patchStatus({ refreshing: false }) })
  }, [patchStatus, reloadResource, resetForm])

  const save = () => submitConfigSave({
    loaded, view, secrets: edit.secrets, busy, mountedRef, patchStatus,
    onSaved: (updated) => { setSaved(updated); resetForm(); patchStatus({ notice: savedNotice(savedLabel, updated.namespace_reset_notice) }) },
  })
  return {
    resource, loaded, ...view, secrets: edit.secrets, probes, generation, refreshGen, ...status, busy,
    patchConfig, setNumericText, updateSecret, testConnection, reload, save: () => void save(), discard: () => resetForm(true),
  }
}
export type SystemCacheController = ReturnType<typeof useSystemCacheController>
