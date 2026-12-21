/** Controller hook for `/system/cache`: revisioned CAS saves and clean reload. */
import { useCallback, useEffect, useRef, useState, type RefObject } from "react"
import {
  getSystemCacheConfig, humanizeCacheText, updateSystemCacheConfig,
  type CacheSystemConfigResponse, type SystemCacheConfig,
} from "@/domains/cache"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import { errorMessage } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import {
  ADVANCED_NUMERIC_KEYS, EMPTY_SECRET_DRAFTS, buildSystemConfigUpdate, countConfigChanges,
  parseNumericField, resolveNumericTexts, validateDraftErrors, willResetVectorNamespace, type InfraErrorField, type NumericFieldKey, type SecretDrafts,
} from "./systemCacheForm"

export const CACHE_CONFLICT_MESSAGE = "Cache settings changed since you opened this page"
interface EditState { draft: SystemCacheConfig | null; numericTexts: Partial<Record<NumericFieldKey, string>>; secrets: SecretDrafts }
const CLEAN_EDIT: EditState = { draft: null, numericTexts: {}, secrets: EMPTY_SECRET_DRAFTS }
const INIT_STATUS = { saving: false, refreshing: false, conflict: false, error: null as string | null, notice: null as string | null }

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

const savedNotice = (reset: boolean, savedMessage: string): string => (reset ? `${savedMessage}. A new vector namespace is active for the updated embedding model` : savedMessage)
const resolveLoaded = (saved: CacheSystemConfigResponse | null, res: { status: string; data?: CacheSystemConfigResponse }) => saved ?? (res.status === "ready" ? (res.data ?? null) : null)
function applyNumericText(prev: EditState, base: SystemCacheConfig, key: NumericFieldKey, text: string): EditState {
  const parsed = parseNumericField(key, text)
  return { ...prev, numericTexts: { ...prev.numericTexts, [key]: text }, draft: parsed === null ? prev.draft : { ...(prev.draft ?? base), [key]: parsed } }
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

export function useSystemCacheController(savedMessage = "Cache infrastructure saved") {
  const resource = useScopedResource({ scopeKey: "system:cache:config", load: getSystemCacheConfig })
  const { reload: reloadResource } = resource
  const [saved, setSaved] = useState<CacheSystemConfigResponse | null>(null)
  const [edit, setEdit] = useState<EditState>(CLEAN_EDIT)
  const [generation, setGeneration] = useState(0), [refreshGen, setRefreshGen] = useState(0)
  const [status, setStatus] = useState(INIT_STATUS)
  const mountedRef = useRef(true), reloadSeqRef = useRef(0)
  useEffect(() => { mountedRef.current = true; return () => { mountedRef.current = false } }, [])

  const patchStatus = useCallback((patch: Partial<typeof INIT_STATUS>) => setStatus((prev) => ({ ...prev, ...patch })), [])
  const loaded = resolveLoaded(saved, resource)
  const view = deriveView(loaded, edit)
  const busy = status.saving || status.refreshing

  const resetForm = useCallback((clearNotice = false) => {
    setEdit(CLEAN_EDIT); patchStatus({ conflict: false, error: null, ...(clearNotice ? { notice: null } : {}) }); setGeneration((prev) => prev + 1)
  }, [patchStatus])
  const mutate = (updater: (prev: EditState) => EditState) => { patchStatus({ notice: null, error: null }); setEdit(updater) }
  const patchConfig = (patch: Partial<SystemCacheConfig>) => {
    const base = view.current
    if (!base) return
    // A patched numeric field (a preset's dimensions) replaces any stale typed text for it.
    mutate((prev) => ({ ...prev, numericTexts: Object.fromEntries(Object.entries(prev.numericTexts).filter(([k]) => !(k in patch))), draft: { ...(prev.draft ?? base), ...patch } }))
  }
  const setNumericText = (key: NumericFieldKey, text: string) => {
    const base = view.current
    if (!base) return
    mutate((prev) => applyNumericText(prev, base, key, text))
  }

  const reload = useCallback(() => {
    const seq = ++reloadSeqRef.current
    resetForm(true); setRefreshGen((prev) => prev + 1); patchStatus({ refreshing: true })
    runConfigReload(seq, reloadResource, { mountedRef, reloadSeqRef, onCleared: () => setSaved(null), onBumped: () => setGeneration((prev) => prev + 1), onDone: () => patchStatus({ refreshing: false }) })
  }, [patchStatus, reloadResource, resetForm])

  const save = () => submitConfigSave({
    loaded, view, secrets: edit.secrets, busy, mountedRef, patchStatus,
    onSaved: (updated) => { setSaved(updated); resetForm(); patchStatus({ notice: savedNotice(updated.namespace_reset_notice, savedMessage) }) },
  })
  return {
    resource, loaded, ...view, secrets: edit.secrets, generation, refreshGen, ...status, busy,
    patchConfig, setNumericText, reload, save: () => void save(), discard: () => resetForm(true),
  }
}
export type SystemCacheController = ReturnType<typeof useSystemCacheController>
