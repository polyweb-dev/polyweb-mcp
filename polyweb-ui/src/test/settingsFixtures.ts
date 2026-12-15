/** Backend `SettingsResolution` wire fixtures for the settings page tests. */

type Provenance = "system_default" | "project_override" | "system_constrained"

interface FieldSeed {
  value: unknown
  systemDefault?: unknown
  override?: unknown
  provenance?: Provenance
  limit?: unknown
  constraintApplied?: boolean
  overrideAllowed?: boolean
}

const DEFAULT_SEEDS: Record<string, FieldSeed> = {
  "routing.fallback_policy": { value: "chained" },
  "routing.cost_optimization_preset": { value: "balanced" },
  "routing.max_attempts": { value: 3 },
  "routing.preferred_providers": { value: [] },
  "execution.cache_enabled": { value: true },
  "execution.default_timeout_seconds": { value: 30, limit: 300 },
  "execution.max_fanout_concurrency": { value: 5, limit: 20 },
  "execution.cache_ttl_seconds": { value: 300 },
  "execution.fetch_cache_ttl_seconds": { value: 3600 },
  "execution.cache_scope": { value: "account", limit: "account" },
  "execution.cache_semantic_enabled": { value: false },
  "execution.cache_similarity_threshold": { value: 0.86 },
  "execution.cache_fast_accept_threshold": { value: 0.96 },
  "execution.cache_rerank_verify": { value: true },
  "execution.cache_rerank_threshold": { value: 0.9 },
  "execution.cache_ttl_dynamic_seconds": { value: 180 },
  "execution.cache_ttl_evergreen_seconds": { value: 604800 },
  "execution.serper_intent_routing_enabled": { value: false },
  "execution.serper_intent_model": { value: "typesafe/jev-1.14" },
  "execution.serper_intent_min_confidence": { value: 0.7 },
  "execution.serper_intent_timeout_ms": { value: 800 },
  "trace.detail": { value: "full", limit: "full" },
  "trace.retention_days": { value: null, limit: 90 },
  "system.max_trace_retention_days": { value: 90, overrideAllowed: false },
}

function fieldWire(id: string, seed: FieldSeed) {
  const section = id.startsWith("system.") ? "safety_limits" : (id.split(".")[0] ?? "")
  const override = seed.override ?? null
  return {
    field_name: id,
    section,
    effective_value: seed.value,
    provenance: seed.provenance ?? (override === null ? "system_default" : "project_override"),
    is_null: seed.value === null,
    system_default: seed.systemDefault ?? (override === null ? seed.value : seed.systemDefault),
    project_override: override,
    source_scope: override === null ? "system" : "project",
    override_allowed: seed.overrideAllowed ?? true,
    system_safety_limit: seed.limit ?? null,
    constraint_applied: seed.constraintApplied ?? false,
  }
}

/** One project's resolved settings; `seeds` replace the default field values. */
export function settingsResolutionFixture(options: {
  projectId: string
  projectRevision?: number
  systemRevision?: number
  seeds?: Record<string, FieldSeed>
}) {
  const seeds = { ...DEFAULT_SEEDS, ...options.seeds }
  const fields = Object.fromEntries(Object.entries(seeds).map(([id, seed]) => [id, fieldWire(id, seed)]))
  return {
    namespace: "settings",
    fields,
    effective_settings: {},
    provenance_by_field: {},
    system_revision: options.systemRevision ?? 1,
    project_revision: options.projectRevision ?? 4,
    project_id: options.projectId,
    schema_version: 2,
    overrides: {},
  }
}

/** Backend `SerperIntentConfigResponse` wire fixture; overrides use wire names. */
export function serperIntentConfigFixture(
  projectId: string,
  overrides: Record<string, unknown> = {}
): Record<string, unknown> {
  return {
    project_id: projectId,
    revision: 4,
    system_revision: 1,
    enabled: true,
    base_url: null,
    effective_base_url: "https://openrouter.ai",
    model: "typesafe/jev-1.14",
    min_confidence: 0.7,
    timeout_ms: 800,
    enabled_override: true,
    base_url_override: null,
    model_override: null,
    min_confidence_override: null,
    timeout_ms_override: null,
    system_enabled: false,
    system_base_url: null,
    system_model: "typesafe/jev-1.14",
    system_min_confidence: 0.7,
    system_timeout_ms: 800,
    api_key_configured: false,
    system_api_key_configured: false,
    ...overrides,
  }
}
