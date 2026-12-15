/** Wire contracts for `/api/v1/projects/{project_id}/cache/models` reranker and classifier overrides. */
import type { ClassifierBackendKind, RerankBackendKind } from "./systemCacheTypes"

export const PROJECT_CACHE_MODEL_SLOTS = ["rerank", "classifier"] as const
/** A project-overridable cache model; also its vault key slot and probe target. */
export type ProjectCacheModelSlot = (typeof PROJECT_CACHE_MODEL_SLOTS)[number]

/** Per-project overrides; a null backend inherits the system cache model (and ignores its URL and model). */
export interface ProjectCacheModelOverrides {
  rerank_backend: RerankBackendKind | null; rerank_base_url: string | null; rerank_model: string | null
  classifier_backend: ClassifierBackendKind | null; classifier_base_url: string | null; classifier_model: string | null
}
/** The system cache models a project inherits while it has no override. */
export interface ProjectCacheModelsSystemDefaults {
  rerank_backend: RerankBackendKind; rerank_base_url: string | null; rerank_model: string | null
  classifier_backend: ClassifierBackendKind; classifier_base_url: string | null; classifier_model: string | null
}
export interface ProjectCacheModelsResponse {
  project_id: string
  /** The project settings revision, shared with `PUT /projects/{id}/settings`. */
  revision: number
  config: ProjectCacheModelOverrides
  system_defaults: ProjectCacheModelsSystemDefaults
  secrets: Record<`${ProjectCacheModelSlot}_configured`, boolean>
}
export type ProjectCacheModelKeyFields = Partial<Record<`${ProjectCacheModelSlot}_api_key`, string>>
/** A write at `expected_revision`; key and clear fields are write-only and need `credentials.manage_private`. */
export type ProjectCacheModelsUpdate = { expected_revision: number; config: ProjectCacheModelOverrides } & ProjectCacheModelKeyFields &
  Partial<Record<`clear_${ProjectCacheModelSlot}_api_key`, boolean>>
/** Probe one draft endpoint; omitted keys fall back to the stored vault key of the project override. */
export type ProjectCacheModelProbeRequest = { target: ProjectCacheModelSlot } & Partial<ProjectCacheModelOverrides> & ProjectCacheModelKeyFields
