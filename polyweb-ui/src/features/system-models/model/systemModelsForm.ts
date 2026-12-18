/** Pure view derivation, diff counting, and write payload for the system Models page. */
import {
  ACTIVE_CAPABILITIES, countDraftChanges, draftFromBinding, embeddingFingerprintChanges, toBindingUpdate, validateDraft,
  type ActiveCapability, type BindingDraft, type BindingErrors, type SystemModelsConfigResponse, type SystemModelsConfigUpdate,
} from "@/domains/models"

export interface ModelsEditState {
  drafts: Partial<Record<ActiveCapability, BindingDraft>>
  /** A pending private-endpoint policy change, or null when untouched. */
  allowPrivate: boolean | null
}
export const CLEAN_MODELS_EDIT: ModelsEditState = { drafts: {}, allowPrivate: null }

export interface ModelsView {
  drafts: Record<ActiveCapability, BindingDraft>
  errors: Record<ActiveCapability, BindingErrors>
  changes: Record<ActiveCapability, number>
  allowPrivate: boolean
  changeCount: number
  invalidCount: number
  /** Saving moves the embedding vector space to a new fingerprint. */
  fingerprintChanges: boolean
}

const perCapability = <T>(fn: (cap: ActiveCapability) => T): Record<ActiveCapability, T> =>
  ({ embedding: fn("embedding"), rerank: fn("rerank"), decisions: fn("decisions") })

export function deriveModelsView(loaded: SystemModelsConfigResponse, edit: ModelsEditState): ModelsView {
  const drafts = perCapability((cap) => edit.drafts[cap] ?? draftFromBinding(loaded[cap]))
  const errors = perCapability((cap) => validateDraft(drafts[cap], cap))
  const changes = perCapability((cap) => (edit.drafts[cap] ? countDraftChanges(loaded[cap], drafts[cap], cap) : 0))
  const allowPrivate = edit.allowPrivate ?? loaded.allow_private_endpoints
  const privateChange = allowPrivate !== loaded.allow_private_endpoints ? 1 : 0
  return {
    drafts, errors, changes, allowPrivate,
    changeCount: ACTIVE_CAPABILITIES.reduce((sum, cap) => sum + changes[cap], privateChange),
    invalidCount: ACTIVE_CAPABILITIES.reduce((sum, cap) => sum + Object.keys(errors[cap]).length, 0),
    fingerprintChanges: embeddingFingerprintChanges(loaded.embedding, drafts.embedding),
  }
}

/** Only changed capabilities go out, so an untouched slot (and its stored key) is never rewritten. */
export function buildModelsUpdate(loaded: SystemModelsConfigResponse, view: ModelsView): SystemModelsConfigUpdate {
  const update: SystemModelsConfigUpdate = { expected_revision: loaded.revision }
  for (const cap of ACTIVE_CAPABILITIES) if (view.changes[cap] > 0) update[cap] = toBindingUpdate(view.drafts[cap], cap)
  return view.allowPrivate !== loaded.allow_private_endpoints ? { ...update, allow_private_endpoints: view.allowPrivate } : update
}

/** Every typed key, so client-side messages never echo one back. */
export const typedKeys = (edit: ModelsEditState): string[] => ACTIVE_CAPABILITIES.map((cap) => edit.drafts[cap]?.api_key ?? "")
