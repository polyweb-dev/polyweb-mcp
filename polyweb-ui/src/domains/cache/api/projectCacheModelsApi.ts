/** Strict HTTP client and boundary decoders for `/api/v1/projects/{project_id}/cache/models`. */
import { requestJson } from "@/shared/api/client"
import { asRecord, decodeOne, readEnum, readInt, readString, type JsonRecord } from "@/shared/api/decode"
import {
  PROJECT_CACHE_MODEL_SLOTS,
  type ProjectCacheModelOverrides, type ProjectCacheModelProbeRequest, type ProjectCacheModelsResponse, type ProjectCacheModelsSystemDefaults, type ProjectCacheModelsUpdate,
} from "../model/projectCacheModelsTypes"
import { CLASSIFIER_BACKENDS, RERANK_BACKENDS, type CacheConnectionTestResponse } from "../model/systemCacheTypes"

// Readers return undefined for a present value of the wrong type, which marks the whole payload invalid.
type Read<T> = T | undefined
const readBool = (r: JsonRecord, k: string): Read<boolean> => (typeof r[k] === "boolean" ? r[k] : undefined)
const optEnum = <T extends string>(r: JsonRecord, k: string, allowed: readonly T[]): Read<T | null> => (r[k] == null ? null : readEnum(r, k, allowed) ?? undefined)
const optString = (r: JsonRecord, k: string): Read<string | null> => {
  if (r[k] == null) return null
  const value = readString(r, k)
  return value === null ? undefined : value.trim() || null
}
const optNat = (r: JsonRecord, k: string, min: number): Read<number | null> => {
  if (r[k] == null) return null
  const value = readInt(r, k)
  return value !== null && value >= min ? value : undefined
}
const isComplete = <T extends object>(row: { [K in keyof T]: Read<T[K]> }): row is T => !Object.values(row).includes(undefined)

function decodeOverrides(raw: unknown): ProjectCacheModelOverrides | null {
  const r = asRecord(raw)
  if (r === null) return null
  const row = {
    rerank_backend: optEnum(r, "rerank_backend", RERANK_BACKENDS), rerank_base_url: optString(r, "rerank_base_url"), rerank_model: optString(r, "rerank_model"),
    classifier_backend: optEnum(r, "classifier_backend", CLASSIFIER_BACKENDS), classifier_base_url: optString(r, "classifier_base_url"), classifier_model: optString(r, "classifier_model"),
  }
  return isComplete<ProjectCacheModelOverrides>(row) ? row : null
}

function decodeSystemDefaults(raw: unknown): ProjectCacheModelsSystemDefaults | null {
  const r = asRecord(raw)
  if (r === null) return null
  const row = {
    rerank_backend: readEnum(r, "rerank_backend", RERANK_BACKENDS) ?? undefined, rerank_base_url: optString(r, "rerank_base_url"), rerank_model: optString(r, "rerank_model"),
    classifier_backend: readEnum(r, "classifier_backend", CLASSIFIER_BACKENDS) ?? undefined, classifier_base_url: optString(r, "classifier_base_url"), classifier_model: optString(r, "classifier_model"),
  }
  return isComplete<ProjectCacheModelsSystemDefaults>(row) ? row : null
}

function decodeSecrets(raw: unknown): ProjectCacheModelsResponse["secrets"] | null {
  const r = asRecord(raw)
  if (r === null) return null
  const row = { rerank_configured: readBool(r, "rerank_configured"), classifier_configured: readBool(r, "classifier_configured") }
  return isComplete<ProjectCacheModelsResponse["secrets"]>(row) ? row : null
}

function decodeModelsResponse(payload: unknown): ProjectCacheModelsResponse | null {
  const row = asRecord(payload)
  if (row === null) return null
  const projectId = readString(row, "project_id")?.trim() || undefined, revision = readInt(row, "revision")
  const decoded = {
    project_id: projectId, revision: revision !== null && revision >= 0 ? revision : undefined,
    config: decodeOverrides(row.config) ?? undefined, system_defaults: decodeSystemDefaults(row.system_defaults) ?? undefined,
    secrets: decodeSecrets(row.secrets) ?? undefined,
  }
  return isComplete<ProjectCacheModelsResponse>(decoded) ? decoded : null
}

const finiteAtLeast = (r: JsonRecord, k: string, min: number): number | null =>
  typeof r[k] === "number" && Number.isFinite(r[k]) && r[k] >= min ? r[k] : null
function decodeProbe(payload: unknown): CacheConnectionTestResponse | null {
  const r = asRecord(payload)
  if (r === null) return null
  const row = {
    target: readEnum(r, "target", PROJECT_CACHE_MODEL_SLOTS) ?? undefined, ok: readBool(r, "ok"), latency_ms: finiteAtLeast(r, "latency_ms", 0) ?? undefined,
    detail: readString(r, "detail") ?? undefined, tested_at: readString(r, "tested_at") ?? undefined, dimension_mismatch: readBool(r, "dimension_mismatch"),
    detected_dimensions: optNat(r, "detected_dimensions", 1), configured_dimensions: optNat(r, "configured_dimensions", 1),
  }
  return isComplete<CacheConnectionTestResponse>(row) ? row : null
}

const projectSegment = (projectId: string) => encodeURIComponent(projectId)

export const getProjectCacheModels = async (projectId: string, signal?: AbortSignal): Promise<ProjectCacheModelsResponse> =>
  decodeOne(await requestJson<unknown>(`/api/v1/projects/${projectSegment(projectId)}/cache/models`, signal ? { signal } : {}), decodeModelsResponse, "project cache models")
export const updateProjectCacheModels = async (projectId: string, update: ProjectCacheModelsUpdate): Promise<ProjectCacheModelsResponse> =>
  decodeOne(
    await requestJson<unknown>(`/api/v1/projects/${projectSegment(projectId)}/cache/models`, { method: "PUT", body: JSON.stringify(update) }),
    decodeModelsResponse, "project cache models"
  )
export const testProjectCacheModelConnection = async (projectId: string, payload: ProjectCacheModelProbeRequest): Promise<CacheConnectionTestResponse> =>
  decodeOne(
    await requestJson<unknown>(`/api/v1/projects/${projectSegment(projectId)}/cache/models/test-connection`, { method: "POST", body: JSON.stringify(payload) }),
    decodeProbe, "project cache model connection test"
  )
