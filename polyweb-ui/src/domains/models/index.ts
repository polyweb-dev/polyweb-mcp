/** Public entry of the Models domain: the shared Model & Intelligence Registry. */
export { getProjectModelsConfig, getSystemModelsConfig, updateProjectModelsConfig, updateSystemModelsConfig } from "./api/modelsApi"
export { ACTIVE_CAPABILITIES } from "./model/modelsTypes"
export {
  applyEnabled, countDraftChanges, draftFromBinding, embeddingFingerprintChanges, findPreset, isBindingActive, toBindingUpdate, validateDraft,
} from "./model/bindingDraft"
export { CAPABILITY_COPY, bindingSummary } from "./model/modelFormat"
export { CapabilityBindingEditor } from "./ui/CapabilityBindingEditor"
export { CapabilityTester } from "./ui/CapabilityTester"
export type {
  ActiveCapability, CapabilityBinding, CapabilityBindingUpdate, CapabilitySlot, DeploymentMode, DiscoveredModel, ModelConnectionTestRequest,
  ModelConnectionTestResponse, ModelDiscoveryRequest, ModelDiscoveryResponse, ModelProviderPreset, ProjectModelsConfig, ProjectModelsConfigUpdate,
  SystemModelsConfig, SystemModelsConfigResponse, SystemModelsConfigUpdate,
} from "./model/modelsTypes"
export type { BindingDraft, BindingErrors } from "./model/bindingDraft"
