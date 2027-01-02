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
      "execution.cache_scope": "Cache scope",
      "execution.cache_semantic_enabled": "Semantic and hybrid matching",
      "execution.cache_similarity_threshold": "Similarity threshold",
      "execution.cache_fast_accept_threshold": "Fast-accept threshold",
      "execution.cache_rerank_verify": "Verify gray-zone matches",
      "execution.cache_rerank_threshold": "Reranker threshold",
      "execution.cache_ttl_dynamic_seconds": "Dynamic query lifetime (seconds)",
      "execution.cache_ttl_evergreen_seconds": "Evergreen query lifetime (seconds)",
      "execution.scrapecreators_max_credits_per_call": "Max credits per call",
      "execution.scrapecreators_multi_credit_enabled": "Multi-credit operations",
      "execution.scrapecreators_paid_transcript_enabled": "Paid AI transcription",
      "execution.scrapecreators_upstream_cache_enabled": "ScrapeCreators upstream cache reads",
      "execution.scrapecreators_fetch_cache_ttl_seconds": "ScrapeCreators fetch cache lifetime (seconds)",
      "trace.detail": "Payload detail",
      "trace.retention_days": "Retention",
    })
    expect(fieldLabel("system.max_timeout_seconds")).toBe("system.max_timeout_seconds")
  })

  it("formats values", () => {
    expect(formatSettingsValue("trace.detail", "metadata")).toBe("Metadata only")
    expect(formatSettingsValue("execution.cache_scope", "project_private_write")).toBe("Shared read, private write")
    expect(formatSettingsValue("execution.cache_enabled", false)).toBe("Off")
    expect(formatSettingsValue("unknown", [])).toBe("None")
    expect(formatSettingsValue("unknown", ["a", "b"])).toBe("a, b")
    expect(formatSettingsValue("trace.retention_days", 30)).toBe("30")
    expect(formatSettingsValue("trace.retention_days", null)).toBe("Keep all traces")
  })
})
