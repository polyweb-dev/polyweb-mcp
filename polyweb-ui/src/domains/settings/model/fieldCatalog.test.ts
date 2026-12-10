import { describe, expect, it } from "vitest"
import { FIELD_SPECS, fieldLabel, formatSettingsValue } from "./fieldCatalog"

describe("field catalog", () => {
  it("labels the editable fields per the contract", () => {
    expect(Object.fromEntries(Object.entries(FIELD_SPECS).map(([id, spec]) => [id, spec.label]))).toEqual({
      "routing.fallback_policy": "Fallback policy",
      "routing.max_attempts": "Max attempts",
      "execution.cache_enabled": "Cache",
      "execution.default_timeout_seconds": "Timeout (seconds)",
      "execution.max_fanout_concurrency": "Fan-out concurrency",
      "execution.cache_ttl_seconds": "Cache lifetime (seconds)",
      "execution.fetch_cache_ttl_seconds": "Fetch cache lifetime (seconds)",
      "execution.cache_scope": "Cache isolation scope",
      "execution.cache_semantic_enabled": "Semantic & hybrid cache",
      "execution.cache_similarity_threshold": "Similarity floor",
      "execution.cache_fast_accept_threshold": "Fast-accept threshold",
      "execution.cache_rerank_verify": "Verify gray-zone matches with reranker",
      "execution.cache_rerank_threshold": "Rerank equivalence threshold",
      "execution.fanout_rerank_enabled": "Post-RRF fan-out snippet rerank",
      "execution.cache_ttl_dynamic_seconds": "Dynamic category TTL (seconds)",
      "execution.cache_ttl_semi_static_seconds": "Semi-static category TTL (seconds)",
      "execution.cache_ttl_evergreen_seconds": "Evergreen category TTL (seconds)",
      "trace.detail": "Payload detail",
      "trace.retention_days": "Retention",
    })
    expect(fieldLabel("system.max_timeout_seconds")).toBe("system.max_timeout_seconds")
  })

  it("formats values", () => {
    expect(formatSettingsValue("trace.detail", "metadata")).toBe("Metadata only")
    expect(formatSettingsValue("execution.cache_enabled", false)).toBe("Off")
    expect(formatSettingsValue("unknown", [])).toBe("None")
    expect(formatSettingsValue("unknown", ["a", "b"])).toBe("a, b")
    expect(formatSettingsValue("trace.retention_days", 30)).toBe("30")
    expect(formatSettingsValue("trace.retention_days", null)).toBe("Keep all traces")
  })
})
