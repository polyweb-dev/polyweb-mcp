/** Strict HTTP client and boundary decoders for the Model & Intelligence Registry endpoints. */
import { requestJson } from "@/shared/api/client"
import { asRecord, decodeList, decodeOne, readEnum, readInt, readMembers, readString, type JsonRecord } from "@/shared/api/decode"
import {
  CAPABILITY_SLOTS, DEPLOYMENT_MODES, MODEL_PROTOCOLS,
  type CapabilityBinding, type CapabilitySlot, type ModelProtocol, type ModelProviderPreset,
  type SystemModelsConfig, type SystemModelsConfigResponse, type SystemModelsConfigUpdate,
} from "../model/modelsTypes"

const SYSTEM_CONFIG_PATH = "/api/v1/system/models/config"
type Read<T> = T | undefined
const req = <T>(v: T | null): Read<T> => (v === null ? undefined : v)
const readBool = (r: JsonRecord, k: string): Read<boolean> => (typeof r[k] === "boolean" ? r[k] : undefined)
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

const send = async <T>(path: string, decode: (raw: unknown) => T | null, label: string, init: RequestInit = {}): Promise<T> =>
  decodeOne(await requestJson<unknown>(path, init), decode, label)

export const getSystemModelsConfig = (signal?: AbortSignal): Promise<SystemModelsConfigResponse> =>
  send(SYSTEM_CONFIG_PATH, decodeSystemResponse, "system models config", signal ? { signal } : {})
export const updateSystemModelsConfig = (update: SystemModelsConfigUpdate): Promise<SystemModelsConfigResponse> =>
  send(SYSTEM_CONFIG_PATH, decodeSystemResponse, "system models config", { method: "PUT", body: JSON.stringify(update) })
