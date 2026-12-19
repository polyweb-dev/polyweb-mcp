/** Strict HTTP client and boundary decoders for the Model & Intelligence Registry endpoints. */
import { requestJson } from "@/shared/api/client"
import { asRecord, decodeList, decodeOne, readEnum, readInt, readMembers, readString, type JsonRecord } from "@/shared/api/decode"
import {
  CAPABILITY_SLOTS, DEPLOYMENT_MODES, MODEL_PROTOCOLS,
  type CapabilityBinding, type CapabilitySlot, type DiscoveredModel, type ModelConnectionTestRequest, type ModelConnectionTestResponse,
  type ModelDiscoveryRequest, type ModelDiscoveryResponse, type ModelProtocol, type ModelProviderPreset, type ProjectModelsConfig,
  type ProjectModelsConfigUpdate, type SystemModelsConfig, type SystemModelsConfigResponse, type SystemModelsConfigUpdate,
} from "../model/modelsTypes"

const SYSTEM_CONFIG_PATH = "/api/v1/system/models/config"
const SYSTEM_DISCOVER_PATH = "/api/v1/system/models/discover"
const SYSTEM_TEST_PATH = "/api/v1/system/models/test-connection"
// Readers return undefined for a present value of the wrong type, which marks the whole payload invalid.
type Read<T> = T | undefined
const req = <T>(v: T | null): Read<T> => (v === null ? undefined : v)
const readBool = (r: JsonRecord, k: string): Read<boolean> => (typeof r[k] === "boolean" ? r[k] : undefined)
const readNum = (r: JsonRecord, k: string): Read<number> => (typeof r[k] === "number" && Number.isFinite(r[k]) && r[k] >= 0 ? r[k] : undefined)
const opt = <T>(r: JsonRecord, k: string, fn: (r: JsonRecord, k: string) => Read<T>): Read<T | null> => (r[k] == null ? null : fn(r, k))
const optStr = (r: JsonRecord, k: string): Read<string | null> => opt(r, k, (x, y) => req(readString(x, y)))
const readMinInt = (r: JsonRecord, k: string, min: number): Read<number> => {
  const n = readInt(r, k)
  return n !== null && n >= min ? n : undefined
}
const optPosInt = (r: JsonRecord, k: string): Read<number | null> => opt(r, k, (x, y) => readMinInt(x, y, 1))

function decodeShape<T extends object>(raw: unknown, build: (r: JsonRecord) => { [K in keyof T]: Read<T[K]> }): T | null {
  const row = asRecord(raw), out = row ? build(row) : null
  return out && !Object.values(out).includes(undefined) ? (out as T) : null
}

function decodeStringMap(raw: unknown): Record<string, string> | null {
  const r = asRecord(raw)
  if (r === null) return null
  return Object.fromEntries(Object.entries(r).filter((entry): entry is [string, string] => typeof entry[1] === "string"))
}

function decodeProtocolMap(raw: unknown): Partial<Record<CapabilitySlot, ModelProtocol>> {
  const r = asRecord(raw) ?? {}
  const out: Partial<Record<CapabilitySlot, ModelProtocol>> = {}
  for (const slot of CAPABILITY_SLOTS) {
    const protocol = readEnum(r, slot, MODEL_PROTOCOLS)
    if (protocol !== null) out[slot] = protocol
  }
  return out
}

function decodeUrlMap(raw: unknown): Partial<Record<CapabilitySlot, string>> {
  const r = asRecord(raw) ?? {}
  const out: Partial<Record<CapabilitySlot, string>> = {}
  for (const slot of CAPABILITY_SLOTS) {
    const url = readString(r, slot)
    if (url) out[slot] = url
  }
  return out
}

const decodePreset = (raw: unknown): ModelProviderPreset | null => decodeShape<ModelProviderPreset>(raw, (r) => ({
  id: req(readString(r, "id")), label: req(readString(r, "label")), deployment_mode: req(readEnum(r, "deployment_mode", DEPLOYMENT_MODES)),
  protocol: req(readEnum(r, "protocol", MODEL_PROTOCOLS)), capability_protocols: decodeProtocolMap(r.capability_protocols),
  default_base_url: optStr(r, "default_base_url"), capability_base_urls: decodeUrlMap(r.capability_base_urls),
  discovery_strategy: req(readString(r, "discovery_strategy")),
  requires_api_key: readBool(r, "requires_api_key"), supports_keyless: readBool(r, "supports_keyless"),
  docs_url: optStr(r, "docs_url"), api_key_url: optStr(r, "api_key_url"), supported_capabilities: readMembers(r, "supported_capabilities", CAPABILITY_SLOTS),
}))

const decodeBinding = (raw: unknown): CapabilityBinding | null => decodeShape<CapabilityBinding>(raw, (r) => ({
  enabled: readBool(r, "enabled"), deployment_mode: req(readEnum(r, "deployment_mode", DEPLOYMENT_MODES)), provider_preset: req(readString(r, "provider_preset")),
  backend: req(readEnum(r, "backend", MODEL_PROTOCOLS)), base_url: optStr(r, "base_url"), model: optStr(r, "model"), dimensions: optPosInt(r, "dimensions"),
  timeout_ms: readMinInt(r, "timeout_ms", 1), api_key_configured: readBool(r, "api_key_configured"), api_key_hint: optStr(r, "api_key_hint"),
  vault_slot: optStr(r, "vault_slot"), vault_origin: optStr(r, "vault_origin"),
}))
/** A nullable binding: null stays null, a malformed object marks the payload invalid. */
const optBinding = (r: JsonRecord, k: string): Read<CapabilityBinding | null> => (r[k] == null ? null : req(decodeBinding(r[k])))

const decodeSystemConfig = (raw: unknown): SystemModelsConfig | null => decodeShape<SystemModelsConfig>(raw, (r) => ({
  revision: readMinInt(r, "revision", 0), vault_revision: readMinInt(r, "vault_revision", 0),
  embedding: req(decodeBinding(r.embedding)), rerank: req(decodeBinding(r.rerank)), decisions: req(decodeBinding(r.decisions)), llm: optBinding(r, "llm"),
  allow_private_endpoints: readBool(r, "allow_private_endpoints"), embedding_fingerprint: optStr(r, "embedding_fingerprint"),
}))

function decodeSystemResponse(raw: unknown): SystemModelsConfigResponse | null {
  const config = decodeSystemConfig(raw), row = asRecord(raw)
  if (config === null || row === null || !Array.isArray(row.presets)) return null
  return { ...config, presets: decodeList(row.presets, decodePreset, "model presets") }
}

const decodeProjectConfig = (raw: unknown): ProjectModelsConfig | null => decodeShape<ProjectModelsConfig>(raw, (r) => ({
  project_id: req(readString(r, "project_id")), revision: readMinInt(r, "revision", 0), vault_revision: readMinInt(r, "vault_revision", 0),
  embedding: optBinding(r, "embedding"), rerank: optBinding(r, "rerank"), decisions: optBinding(r, "decisions"), llm: optBinding(r, "llm"),
  system_defaults: r.system_defaults == null ? null : req(decodeSystemConfig(r.system_defaults)),
}))

const decodeModel = (raw: unknown): DiscoveredModel | null => decodeShape<DiscoveredModel>(raw, (r) => ({
  id: req(readString(r, "id")), name: req(readString(r, "name")), provider: req(readString(r, "provider")), description: optStr(r, "description"),
  context_length: optPosInt(r, "context_length"), dimensions: optPosInt(r, "dimensions"), pricing: r.pricing == null ? null : req(decodeStringMap(r.pricing)),
  capabilities: readMembers(r, "capabilities", CAPABILITY_SLOTS), raw_id: req(readString(r, "raw_id")),
}))

function decodeDiscovery(raw: unknown): ModelDiscoveryResponse | null {
  const row = asRecord(raw)
  if (row === null || !Array.isArray(row.models)) return null
  const models = decodeList(row.models, decodeModel, "discovered models")
  return decodeShape<ModelDiscoveryResponse>(raw, (r) => ({
    ok: readBool(r, "ok"), models, provider_preset: req(readString(r, "provider_preset")), capability: req(readEnum(r, "capability", CAPABILITY_SLOTS)),
    endpoint_url: optStr(r, "endpoint_url"), cached: readBool(r, "cached"), fetched_at: req(readString(r, "fetched_at")),
    manual_entry_allowed: readBool(r, "manual_entry_allowed"), error: optStr(r, "error"), status_code: optPosInt(r, "status_code"),
  }))
}

const decodeConnectionTest = (raw: unknown): ModelConnectionTestResponse | null => decodeShape<ModelConnectionTestResponse>(raw, (r) => ({
  ok: readBool(r, "ok"), capability: req(readEnum(r, "capability", CAPABILITY_SLOTS)), latency_ms: readNum(r, "latency_ms"),
  dimensions: optPosInt(r, "dimensions"), configured_dimensions: optPosInt(r, "configured_dimensions"), dimension_mismatch: readBool(r, "dimension_mismatch"),
  score: opt(r, "score", readNum), decision: r.decision == null ? null : req(asRecord(r.decision)), details: optStr(r, "details"), error: optStr(r, "error"),
  tested_at: req(readString(r, "tested_at")),
}))

const send = async <T>(path: string, decode: (raw: unknown) => T | null, label: string, init: RequestInit = {}): Promise<T> =>
  decodeOne(await requestJson<unknown>(path, init), decode, label)
const json = (method: "PUT" | "POST", body: unknown, signal?: AbortSignal): RequestInit => ({ method, body: JSON.stringify(body), ...(signal ? { signal } : {}) })
const projectPath = (projectId: string) => `/api/v1/projects/${encodeURIComponent(projectId)}/models/config`

export const getSystemModelsConfig = (signal?: AbortSignal): Promise<SystemModelsConfigResponse> =>
  send(SYSTEM_CONFIG_PATH, decodeSystemResponse, "system models config", signal ? { signal } : {})
export const updateSystemModelsConfig = (update: SystemModelsConfigUpdate): Promise<SystemModelsConfigResponse> =>
  send(SYSTEM_CONFIG_PATH, decodeSystemResponse, "system models config", json("PUT", update))
export const discoverModels = (request: ModelDiscoveryRequest, signal?: AbortSignal): Promise<ModelDiscoveryResponse> =>
  send(SYSTEM_DISCOVER_PATH, decodeDiscovery, "model discovery", json("POST", request, signal))
export const testModelConnection = (request: ModelConnectionTestRequest, signal?: AbortSignal): Promise<ModelConnectionTestResponse> =>
  send(SYSTEM_TEST_PATH, decodeConnectionTest, "model connection test", json("POST", request, signal))
export const getProjectModelsConfig = (projectId: string, signal?: AbortSignal): Promise<ProjectModelsConfig> =>
  send(projectPath(projectId), decodeProjectConfig, "project models config", signal ? { signal } : {})
export const updateProjectModelsConfig = (projectId: string, update: ProjectModelsConfigUpdate): Promise<ProjectModelsConfig> =>
  send(projectPath(projectId), decodeProjectConfig, "project models config", json("PUT", update))
