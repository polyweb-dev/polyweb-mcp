/**
 * Project Serper search-intent routes: the secret-safe config read, the
 * revision-bound write (with the optional write-only vault key) and the
 * ephemeral live probe.
 */
import { requestJson } from "@/shared/api/client"
import { asRecord, decodeOne, readEnum, readFlag, readInt, readString } from "@/shared/api/decode"
import type { JsonRecord } from "@/shared/api/decode"
import { SERPER_SEARCH_TYPES } from "../model/serperIntent"
import type {
  SerperIntentConfig,
  SerperIntentConfigUpdate,
  SerperIntentTestRequest,
  SerperIntentTestResult,
} from "../model/serperIntent"

function configPath(projectId: string): string {
  return `/api/v1/projects/${encodeURIComponent(projectId)}/serper-intent/config`
}

function testConnectionPath(projectId: string): string {
  return `/api/v1/projects/${encodeURIComponent(projectId)}/serper-intent/test-connection`
}

function readFinite(record: JsonRecord, key: string): number | null {
  const value = record[key]
  return typeof value === "number" && Number.isFinite(value) ? value : null
}

function readNullableString(record: JsonRecord, key: string): string | null {
  return readString(record, key)?.trim() || null
}

interface RequiredParts {
  projectId: string
  revision: number
  systemRevision: number
  effectiveBaseUrl: string
  model: string
  minConfidence: number
  timeoutMs: number
}

function readRequired(row: JsonRecord): RequiredParts | null {
  const parts = {
    projectId: readString(row, "project_id"),
    revision: readInt(row, "revision"),
    systemRevision: readInt(row, "system_revision"),
    effectiveBaseUrl: readString(row, "effective_base_url"),
    model: readString(row, "model"),
    minConfidence: readFinite(row, "min_confidence"),
    timeoutMs: readInt(row, "timeout_ms"),
  }
  return Object.values(parts).includes(null) ? null : (parts as RequiredParts)
}

/** Decode one config view; a missing required field rejects the whole body. */
function decodeSerperIntentConfig(payload: unknown): SerperIntentConfig | null {
  const row = asRecord(payload)
  const required = row === null ? null : readRequired(row)
  if (row === null || required === null || typeof row.enabled !== "boolean") return null
  return {
    ...required,
    enabled: row.enabled,
    baseUrl: readNullableString(row, "base_url"),
    baseUrlOverride: readNullableString(row, "base_url_override"),
    systemBaseUrl: readNullableString(row, "system_base_url"),
    apiKeyConfigured: readFlag(row, "api_key_configured"),
    systemApiKeyConfigured: readFlag(row, "system_api_key_configured"),
  }
}

/** Decode one probe outcome; an unknown vertical reads as `null`. */
function decodeSerperIntentTestResult(payload: unknown): SerperIntentTestResult | null {
  const row = asRecord(payload)
  if (row === null || typeof row.ok !== "boolean") return null
  const latencyMs = readFinite(row, "latency_ms")
  const detail = readString(row, "detail")
  const testedAt = readString(row, "tested_at")
  if (latencyMs === null || detail === null || testedAt === null) return null
  return {
    ok: row.ok,
    latencyMs,
    detail,
    selectedSearchType: readEnum(row, "selected_search_type", SERPER_SEARCH_TYPES),
    confidence: readFinite(row, "confidence"),
    model: readNullableString(row, "model"),
    testedAt,
  }
}

/** Read the project's Serper intent routing config and key status. */
export async function getSerperIntentConfig(
  projectId: string,
  signal?: AbortSignal
): Promise<SerperIntentConfig> {
  const payload = await requestJson<unknown>(
    configPath(projectId),
    signal === undefined ? {} : { signal }
  )
  return decodeOne(payload, decodeSerperIntentConfig, "search intent routing config")
}

/** Write one revision-bound update; a stale revision answers 409. */
export async function updateSerperIntentConfig(
  projectId: string,
  update: SerperIntentConfigUpdate
): Promise<SerperIntentConfig> {
  const payload = await requestJson<unknown>(configPath(projectId), {
    method: "PUT",
    body: JSON.stringify(update),
  })
  return decodeOne(payload, decodeSerperIntentConfig, "search intent routing config")
}

/** Probe the classifier with unsaved values; nothing is stored. */
export async function testSerperIntentConnection(
  projectId: string,
  request: SerperIntentTestRequest
): Promise<SerperIntentTestResult> {
  const payload = await requestJson<unknown>(testConnectionPath(projectId), {
    method: "POST",
    body: JSON.stringify(request),
  })
  return decodeOne(payload, decodeSerperIntentTestResult, "search intent connection test")
}
