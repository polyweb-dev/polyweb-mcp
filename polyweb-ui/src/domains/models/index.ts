/** Public entry of the Models domain: the shared Model & Intelligence Registry. */
export { getSystemModelsConfig, updateSystemModelsConfig } from "./api/modelsApi"
export { ACTIVE_CAPABILITIES } from "./model/modelsTypes"
export {
  applyEnabled, countDraftChanges, draftFromBinding, embeddingFingerprintChanges, isBindingActive, toBindingUpdate, validateDraft,
} from "./model/bindingDraft"
export { CAPABILITY_COPY, bindingSummary } from "./model/modelFormat"
export type { ActiveCapability, SystemModelsConfigResponse, SystemModelsConfigUpdate } from "./model/modelsTypes"
export type { BindingDraft, BindingErrors } from "./model/bindingDraft"
