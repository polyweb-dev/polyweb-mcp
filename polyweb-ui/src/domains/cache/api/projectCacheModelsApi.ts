/** Strict HTTP client and boundary decoders for `/api/v1/projects/{project_id}/cache/models`. */
import { requestJson } from "@/shared/api/client"
import { asRecord, decodeOne, readEnum, readFlag, readInt, readString, type JsonRecord } from "@/shared/api/decode"
import type {
  ProjectCacheModelOverrides, ProjectCacheModelProbeRequest, ProjectCacheModelsResponse, ProjectCacheModelsSystemDefaults, ProjectCacheModelsUpdate,
} from "../model/projectCacheModelsTypes"
import { CACHE_TEST_TARGETS, CLASSIFIER_BACKENDS, RERANK_BACKENDS, type CacheConnectionTestResponse } from "../model/systemCacheTypes"

// Readers return undefined for a present value of the wrong type, which marks the whole payload invalid.
type Read<T> = T | undefined
const optEnum = <T extends string>(r: JsonRecord, k: string, allowed: readonly T[]): Read<T | null> => (r[k] == null ? null : readEnum(r, k, allowed) ?? undefined)
const optString = (r: JsonRecord, k: string): Read<string | null> => {
  if (r[k] == null) return null
  const value = readString(r, k)
  return value === null ? undefined : value.trim() || null
}
const isComplete = <T extends object>(row: { [K in keyof T]: Read<T[K]> }): row is T => !Object.values(row).includes(undefined)

function decodeOverrides(raw: unknown): ProjectCacheModelOverrides | null {
  const r = asRecord(raw) ?? {}
  const row = {
    rerank_backend: optEnum(r, "rerank_backend", RERANK_BACKENDS), rerank_base_url: optString(r, "rerank_base_url"), rerank_model: optString(r, "rerank_model"),
    classifier_backend: optEnum(r, "classifier_backend", CLASSIFIER_BACKENDS), classifier_base_url: optString(r, "classifier_base_url"), classifier_model: optString(r, "classifier_model"),
  }
  return isComplete<ProjectCacheModelOverrides>(row) ? row : null
}

function decodeSystemDefaults(raw: unknown): ProjectCacheModelsSystemDefaults | null {
  const r = asRecord(raw) ?? {}
  const row = {
    rerank_backend: readEnum(r, "rerank_backend", RERANK_BACKENDS) ?? undefined, rerank_base_url: optString(r, "rerank_base_url"), rerank_model: optString(r, "rerank_model"),
    classifier_backend: readEnum(r, "classifier_backend", CLASSIFIER_BACKENDS) ?? undefined, classifier_base_url: optString(r, "classifier_base_url"), classifier_model: optString(r, "classifier_model"),
  }
  return isComplete<ProjectCacheModelsSystemDefaults>(row) ? row : null
}

function decodeModelsResponse(payload: unknown): ProjectCacheModelsResponse | null {
  const row = asRecord(payload)
  if (row === null) return null
  const projectId = readString(row, "project_id"), revision = readInt(row, "revision")
  const config = decodeOverrides(row.config), defaults = decodeSystemDefaults(row.system_defaults), secrets = asRecord(row.secrets) ?? {}
  if (!projectId || revision === null || revision < 0 || config === null || defaults === null) return null
  return {
    project_id: projectId, revision, config, system_defaults: defaults,
    secrets: { rerank_configured: readFlag(secrets, "rerank_configured"), classifier_configured: readFlag(secrets, "classifier_configured") },
  }
}

const finiteAtLeast = (r: JsonRecord, k: string, min: number): number | null =>
  typeof r[k] === "number" && Number.isFinite(r[k]) && r[k] >= min ? r[k] : null
function decodeProbe(payload: unknown): CacheConnectionTestResponse | null {
  const r = asRecord(payload)
  if (r === null) return null
  const target = readEnum(r, "target", CACHE_TEST_TARGETS), latency = finiteAtLeast(r, "latency_ms", 0)
  const detail = readString(r, "detail"), testedAt = readString(r, "tested_at")
  if (target === null || typeof r.ok !== "boolean" || latency === null || detail === null || testedAt === null) return null
  return {
    target, ok: r.ok, latency_ms: latency, detail, tested_at: testedAt, dimension_mismatch: readFlag(r, "dimension_mismatch"),
    detected_dimensions: finiteAtLeast(r, "detected_dimensions", 1), configured_dimensions: finiteAtLeast(r, "configured_dimensions", 1),
  }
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
