import { useCallback, useState } from "react"
import { getSerperIntentConfig, updateSerperIntentConfig } from "@/domains/settings"
import type { SerperIntentConfig, SerperIntentConfigUpdate } from "@/domains/settings"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import { errorMessage } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import type { ScopedResourceState } from "@/shared/lib/useScopedResource"
import {
  SERPER_INTENT_PRESETS,
  buildIntentProbe,
  buildIntentUpdate,
  storedForm,
  validateIntentForm,
} from "./serperIntentForm"
import type { IntentErrors, IntentForm } from "./serperIntentForm"
import { useSerperIntentProbe } from "./useSerperIntentProbe"
import type { IntentProbeState } from "./useSerperIntentProbe"

export const INTENT_SAVED = "Search intent routing saved"
export const INTENT_INVALID = "Fix the highlighted fields before saving"
export const INTENT_FORBIDDEN = "You do not have permission to change search intent routing."
const INTENT_SAVE_FAILED = "Search intent routing could not be saved."

export interface SerperIntentController {
  config: ScopedResourceState<SerperIntentConfig>
  /** Stored values merged with the draft; `null` until the config loads. */
  form: IntentForm | null
  errors: IntentErrors
  /** True whenever any draft field differs from the stored config (even if currently invalid). */
  dirty: boolean
  /** Pending write body; `null` while nothing changed. */
  update: SerperIntentConfigUpdate | null
  patch: (next: Partial<IntentForm>) => void
  applyPreset: (presetId: string) => void
  save: () => Promise<void>
  discard: () => void
  reload: () => void
  test: () => void
  probe: IntentProbeState
  saving: boolean
  message: string | null
  notice: string | null
  /** A save met a stale revision; the section offers a reload. */
  conflict: boolean
}

interface SaveStatus {
  saving: boolean
  conflict: boolean
  message: string | null
  notice: string | null
}

const IDLE_STATUS: SaveStatus = { saving: false, conflict: false, message: null, notice: null }

interface Options {
  accountId: string
  projectId: string
  /** Latest project revision the settings page saw; writes never go below it. */
  knownRevision: number | null
  canManageKey: boolean
  onSaved?: (config: SerperIntentConfig) => void
}

interface IntentView {
  form: IntentForm | null
  errors: IntentErrors
  update: SerperIntentConfigUpdate | null
}

/** The shown form, its errors and the pending write; all derived on render. */
function deriveView(
  loaded: SerperIntentConfig | null,
  values: Partial<IntentForm>,
  options: { canManageKey: boolean; knownRevision: number | null }
): IntentView {
  if (loaded === null) return { form: null, errors: {}, update: null }
  const form = { ...storedForm(loaded), ...values }
  const expectedRevision = Math.max(loaded.revision, options.knownRevision ?? 0)
  return {
    form,
    errors: validateIntentForm(form),
    update: buildIntentUpdate(form, loaded, { canManageKey: options.canManageKey, expectedRevision }),
  }
}

/** A probe needs a usable endpoint, model, and optional key; invalid numbers fall back to the stored ones. */
export function canProbe(errors: IntentErrors): boolean {
  return errors.baseUrl === undefined && errors.model === undefined && errors.apiKey === undefined
}

/** Redact a typed key (literal or URL-encoded) from any failure message before it reaches the DOM. */
function saveFailure(error: unknown, key: string | undefined): string {
  if (isForbidden(error)) return INTENT_FORBIDDEN
  const message = errorMessage(error, INTENT_SAVE_FAILED)
  if (!key) return message
  const encoded = encodeURIComponent(key)
  const first = message.split(key).join("••••")
  return encoded !== key ? first.split(encoded).join("••••") : first
}

/**
 * Search intent routing controller of one project. The draft is keyed to the
 * loaded revision, so a save, reload or discard drops it by derivation. Save
 * sends only the changed fields at the newest known revision; a 409 keeps the
 * draft and asks for a reload.
 */
export function useSerperIntentController(options: Options): SerperIntentController {
  const { accountId, projectId, knownRevision, canManageKey, onSaved } = options
  const scopeKey = `${accountId}:${projectId}:serper-intent`
  const resource = useScopedResource({ scopeKey, load: (signal) => getSerperIntentConfig(projectId, signal) })
  const probe = useSerperIntentProbe(projectId)
  const [saved, setSaved] = useState<{ scopeKey: string; data: SerperIntentConfig } | null>(null)
  const [draft, setDraft] = useState<{ key: string; values: Partial<IntentForm> } | null>(null)
  const [generation, setGeneration] = useState(0)
  const [status, setStatus] = useState<SaveStatus>(IDLE_STATUS)
  const { reload: reloadResource } = resource
  const { reset: resetProbe } = probe

  const config: ScopedResourceState<SerperIntentConfig> = saved?.scopeKey === scopeKey ? { status: "ready", data: saved.data } : resource
  const loaded = config.status === "ready" ? config.data : null
  const draftKey = loaded === null ? "" : `${scopeKey}:${loaded.revision}:${generation}`
  const values = draft?.key === draftKey ? draft.values : {}
  const { form, errors, update } = deriveView(loaded, values, { canManageKey, knownRevision })
  const stored = loaded === null ? null : storedForm(loaded)
  const dirty =
    form !== null &&
    stored !== null &&
    (Object.keys(stored) as Array<keyof IntentForm>).some((k) => form[k] !== stored[k])

  const patch = (next: Partial<IntentForm>) => {
    resetProbe()
    setStatus((previous) => ({ ...previous, message: null, notice: null }))
    setDraft({ key: draftKey, values: { ...values, ...next } })
  }

  const applyPreset = (presetId: string) => {
    const preset = SERPER_INTENT_PRESETS.find((candidate) => candidate.id === presetId)
    if (preset !== undefined) patch({ baseUrl: preset.baseUrl, model: preset.model })
  }

  const discard = useCallback(() => {
    resetProbe()
    setGeneration((value) => value + 1)
    setStatus((previous) => ({ ...previous, message: null, notice: null }))
  }, [resetProbe])

  const reload = useCallback(() => {
    setSaved(null)
    discard()
    setStatus(IDLE_STATUS)
    void reloadResource()
  }, [discard, reloadResource])

  const save = async () => {
    if (Object.keys(errors).length > 0) return setStatus((previous) => ({ ...previous, message: INTENT_INVALID }))
    if (update === null) return
    setStatus({ ...IDLE_STATUS, saving: true })
    try {
      const next = await updateSerperIntentConfig(projectId, update)
      setSaved({ scopeKey, data: next })
      resetProbe()
      setStatus({ ...IDLE_STATUS, notice: INTENT_SAVED })
      onSaved?.(next)
    } catch (error) {
      const conflict = isConflict(error)
      setStatus({ ...IDLE_STATUS, conflict, message: conflict ? null : saveFailure(error, update.api_key) })
    }
  }

  const test = () => {
    if (form === null || loaded === null || !canProbe(errors)) return
    probe.run(buildIntentProbe(form, loaded, canManageKey))
  }

  return { config, form, errors, dirty, update, patch, applyPreset, save, discard, reload, test, probe: probe.state, ...status }
}
