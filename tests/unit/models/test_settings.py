"""Typed P03 settings catalog and write-contract validation."""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from polyweb.models.cache import (
    CACHE_SCOPE_CONSTRAINT_ORDER,
    CacheBackendKind,
    CacheRetrievalMode,
    CacheScope,
    ClassifierBackendKind,
    EmbeddingBackendKind,
    RerankBackendKind,
    cache_endpoint_origin,
)
from polyweb.models.contracts import FallbackPolicy
from polyweb.models.projects import (
    TRACE_DETAIL_CONSTRAINT_ORDER,
    ExecutionSettings,
    ProjectCacheModelOverrides,
    ProjectSettingsDocument,
    RoutingSettings,
    TraceDetailPolicy,
    TraceSettings,
)
from polyweb.models.settings import (
    SETTINGS_FIELD_CATALOG,
    SETTINGS_NAMESPACE,
    SETTINGS_SCHEMA_VERSION,
    ProjectSettingsUpdate,
    SettingsCopyMode,
    SettingsCopyRequest,
    SettingsFieldPolicy,
    SystemCacheDefaults,
    SystemExecutionDefaults,
    SystemSafetyLimits,
    SystemSettingsDocument,
    SystemSettingsPayload,
    SystemTraceDefaults,
    resolve_cache_policy,
    resolve_trace_policy,
)


def test_catalog_publishes_consistent_defaults_and_resolution_rules() -> None:
    """Every catalog field is unique, classified, and backed by the system document."""

    field_ids = [spec.field_id for spec in SETTINGS_FIELD_CATALOG]
    assert len(field_ids) == len(set(field_ids))
    assert SETTINGS_NAMESPACE == "projects"
    assert SETTINGS_SCHEMA_VERSION == 4

    system = SystemSettingsDocument(revision=0)
    policies = {spec.field_id: spec.policy for spec in SETTINGS_FIELD_CATALOG}
    assert {
        field_id
        for field_id, policy in policies.items()
        if policy is SettingsFieldPolicy.SYSTEM_ONLY
    } == {
        "system.max_timeout_seconds",
        "system.max_fanout_concurrency",
        "system.max_trace_retention_days",
        "cache.backend",
        "cache.qdrant_url",
        "cache.qdrant_collection",
        "cache.retrieval_mode",
        "cache.embedding_backend",
        "cache.embedding_base_url",
        "cache.embedding_model",
        "cache.embedding_dimensions",
        "cache.rerank_backend",
        "cache.rerank_base_url",
        "cache.rerank_model",
        "cache.classifier_backend",
        "cache.classifier_base_url",
        "cache.classifier_model",
        "cache.lookup_timeout_ms",
        "cache.max_cache_bytes",
        "cache.max_entries",
        "cache.cleanup_interval_seconds",
    }
    for removed_field in (
        "cache.qdrant_grpc_port",
        "cache.qdrant_prefer_grpc",
        "cache.qdrant_credential_id",
        "cache.embedding_credential_id",
        "cache.rerank_protocol",
        "cache.rerank_credential_id",
        "cache.classifier_credential_id",
        "execution.fanout_rerank_enabled",
        "execution.cache_ttl_semi_static_seconds",
    ):
        assert removed_field not in policies
    assert {
        field_id
        for field_id, policy in policies.items()
        if policy is SettingsFieldPolicy.SYSTEM_CONSTRAINED
    } == {
        "execution.default_timeout_seconds",
        "execution.max_fanout_concurrency",
        "execution.cache_scope",
        "trace.detail",
        "trace.retention_days",
    }
    assert policies["routing.fallback_policy"] is SettingsFieldPolicy.PROJECT_OVERRIDE
    assert "routing.preferred_providers" not in policies
    assert "routing.cost_optimization_preset" not in policies
    assert policies["execution.cache_enabled"] is SettingsFieldPolicy.PROJECT_OVERRIDE
    assert policies["execution.default_timeout_seconds"] is SettingsFieldPolicy.SYSTEM_CONSTRAINED
    assert policies["execution.max_fanout_concurrency"] is SettingsFieldPolicy.SYSTEM_CONSTRAINED
    assert policies["system.max_timeout_seconds"] is SettingsFieldPolicy.SYSTEM_ONLY
    assert policies["system.max_fanout_concurrency"] is SettingsFieldPolicy.SYSTEM_ONLY

    for spec in SETTINGS_FIELD_CATALOG:
        default = getattr(getattr(system, spec.section), spec.attribute, None)
        assert default == spec.default, spec.field_id
        if spec.safety_limit_attribute is not None:
            assert getattr(system.safety_limits, spec.safety_limit_attribute) is not None


def test_project_update_distinguishes_omission_null_false_and_zero() -> None:
    """The request contract preserves omission, explicit null, false, and zero."""

    omitted = ProjectSettingsUpdate(
        expected_revision=0,
        execution=ExecutionSettings(cache_ttl_seconds=0),
    )
    assert "routing" not in omitted.model_fields_set
    assert omitted.execution is not None
    assert omitted.execution.model_fields_set == {"cache_ttl_seconds"}
    assert omitted.execution.cache_ttl_seconds == 0
    assert omitted.execution.cache_enabled is None

    explicit_false = ProjectSettingsUpdate(
        expected_revision=0,
        execution=ExecutionSettings(cache_enabled=False),
    )
    assert explicit_false.execution is not None
    assert explicit_false.execution.model_fields_set == {"cache_enabled"}
    assert explicit_false.execution.cache_enabled is False

    reset_field = ProjectSettingsUpdate(
        expected_revision=0,
        execution=ExecutionSettings(cache_enabled=None),
    )
    assert reset_field.execution is not None
    assert reset_field.execution.model_fields_set == {"cache_enabled"}
    assert reset_field.execution.cache_enabled is None

    reset_section = ProjectSettingsUpdate(expected_revision=0, routing=None)
    assert "routing" in reset_section.model_fields_set
    assert reset_section.routing is None

    with pytest.raises(ValidationError):
        RoutingSettings.model_validate({"preferred_providers": []})


def test_project_update_requires_a_section_and_known_fields() -> None:
    """A project write must name an editable section and cannot smuggle fields."""

    with pytest.raises(ValidationError, match="must name routing, execution or trace"):
        ProjectSettingsUpdate(expected_revision=0)
    with pytest.raises(ValidationError):
        ProjectSettingsUpdate.model_validate({"expected_revision": 0, "project_id": "other"})
    with pytest.raises(ValidationError):
        ProjectSettingsUpdate(expected_revision=0, routing=RoutingSettings(max_attempts=11))
    with pytest.raises(ValidationError):
        ProjectSettingsUpdate(
            expected_revision=0,
            routing=RoutingSettings(preferred_providers=("EXA",)),
        )
    with pytest.raises(ValidationError):
        ProjectSettingsUpdate(
            expected_revision=-1,
            routing=RoutingSettings(fallback_policy=FallbackPolicy.FIRST_ONLY),
        )


def test_system_payload_rejects_defaults_above_their_safety_limits() -> None:
    """A system default that already violates its ceiling is invalid."""

    with pytest.raises(ValidationError, match="default_timeout_seconds"):
        SystemSettingsPayload(
            execution=SystemExecutionDefaults(
                default_timeout_seconds=90.0,
                max_fanout_concurrency=5,
            ),
            safety_limits=SystemSafetyLimits(
                max_timeout_seconds=60.0,
                max_fanout_concurrency=6,
            ),
        )
    with pytest.raises(ValidationError, match="max_fanout_concurrency"):
        SystemSettingsPayload(
            execution=SystemExecutionDefaults(
                default_timeout_seconds=30.0,
                max_fanout_concurrency=7,
            ),
            safety_limits=SystemSafetyLimits(
                max_timeout_seconds=60.0,
                max_fanout_concurrency=6,
            ),
        )


def test_timeout_static_minimum_is_enforced_everywhere() -> None:
    """The catalog's one-second minimum must bound defaults, overrides, and ceilings."""

    with pytest.raises(ValidationError):
        ExecutionSettings(default_timeout_seconds=0.5)
    with pytest.raises(ValidationError):
        SystemExecutionDefaults(default_timeout_seconds=0.5)
    with pytest.raises(ValidationError):
        SystemSafetyLimits(max_timeout_seconds=0.5)


def test_timeout_minimum_boundary_is_exact_and_matches_catalog() -> None:
    """Exactly 1.0 is valid; 0.999 is rejected by every timeout contract."""

    minima = {
        spec.field_id: spec.minimum
        for spec in SETTINGS_FIELD_CATALOG
        if spec.field_id in {"execution.default_timeout_seconds", "system.max_timeout_seconds"}
    }
    assert minima == {
        "execution.default_timeout_seconds": 1.0,
        "system.max_timeout_seconds": 1.0,
    }

    assert ExecutionSettings(default_timeout_seconds=1.0).default_timeout_seconds == 1.0
    with pytest.raises(ValidationError):
        ExecutionSettings(default_timeout_seconds=0.999)

    assert SystemExecutionDefaults(default_timeout_seconds=1.0).default_timeout_seconds == 1.0
    with pytest.raises(ValidationError):
        SystemExecutionDefaults(default_timeout_seconds=0.999)

    assert SystemSafetyLimits(max_timeout_seconds=1.0).max_timeout_seconds == 1.0
    with pytest.raises(ValidationError):
        SystemSafetyLimits(max_timeout_seconds=0.999)

    project_update = ProjectSettingsUpdate(
        expected_revision=0,
        execution=ExecutionSettings(default_timeout_seconds=1.0),
    )
    assert project_update.execution is not None
    assert project_update.execution.default_timeout_seconds == 1.0
    with pytest.raises(ValidationError):
        ProjectSettingsUpdate(
            expected_revision=0,
            execution=ExecutionSettings(default_timeout_seconds=0.999),
        )

    system_payload = SystemSettingsPayload(
        execution=SystemExecutionDefaults(default_timeout_seconds=1.0),
        safety_limits=SystemSafetyLimits(max_timeout_seconds=1.0),
    )
    assert system_payload.execution.default_timeout_seconds == 1.0
    assert system_payload.safety_limits.max_timeout_seconds == 1.0


def test_trace_catalog_marks_inheritance_and_system_ceiling_policies() -> None:
    """Trace fields expose their override policy, bounds, and ceiling rules."""

    by_id = {spec.field_id: spec for spec in SETTINGS_FIELD_CATALOG}
    assert "trace.sampling_rate" not in by_id
    assert "trace.payload_redaction" not in by_id
    assert by_id["trace.detail"].policy is SettingsFieldPolicy.SYSTEM_CONSTRAINED
    assert by_id["trace.retention_days"].policy is SettingsFieldPolicy.SYSTEM_CONSTRAINED
    assert by_id["trace.retention_days"].safety_limit_attribute == "max_trace_retention_days"
    assert by_id["trace.retention_days"].minimum == 1
    assert by_id["trace.retention_days"].maximum == 365
    assert by_id["trace.detail"].constraint_order == TRACE_DETAIL_CONSTRAINT_ORDER

    system = SystemSettingsDocument(revision=0)
    assert by_id["trace.detail"].default == system.trace.detail
    assert by_id["trace.retention_days"].default is None
    assert by_id["system.max_trace_retention_days"].policy is SettingsFieldPolicy.SYSTEM_ONLY


def test_trace_update_distinguishes_values_from_omission_and_reset() -> None:
    """Explicit trace values are real overrides, not inheritance."""

    explicit = ProjectSettingsUpdate(
        expected_revision=0,
        trace=TraceSettings(
            detail=TraceDetailPolicy.METADATA,
            retention_days=7,
        ),
    )
    assert explicit.trace is not None
    assert explicit.trace.model_fields_set == {
        "detail",
        "retention_days",
    }

    reset_section = ProjectSettingsUpdate(trace=None, expected_revision=0)
    assert "trace" in reset_section.model_fields_set
    assert reset_section.trace is None

    reset_field = ProjectSettingsUpdate(
        expected_revision=0,
        trace=TraceSettings(retention_days=None),
    )
    assert reset_field.trace is not None
    assert reset_field.trace.model_fields_set == {"retention_days"}
    assert reset_field.trace.retention_days is None

    with pytest.raises(ValidationError):
        TraceSettings.model_validate({"sampling_rate": 0})
    with pytest.raises(ValidationError):
        TraceSettings.model_validate({"payload_redaction": "strict"})
    with pytest.raises(ValidationError):
        ProjectSettingsUpdate(
            expected_revision=0,
            trace=TraceSettings(retention_days=366),
        )
    with pytest.raises(ValidationError):
        SystemTraceDefaults.model_validate({"payload_redaction": "strict"})
    with pytest.raises(ValidationError):
        SystemTraceDefaults.model_validate({"sampling_rate": 0})


def test_resolve_trace_policy_applies_project_values_with_system_ceilings() -> None:
    """Stricter project trace values win; looser ones fall back to the system."""

    system = SystemSettingsDocument(revision=0)
    inherited = resolve_trace_policy(system=system, project=ProjectSettingsDocument())
    assert inherited.detail is TraceDetailPolicy.FULL
    assert inherited.retention_days is None
    assert inherited.captures_payload is True

    stricter = resolve_trace_policy(
        system=system,
        project=ProjectSettingsDocument(
            trace=TraceSettings(
                detail=TraceDetailPolicy.METADATA,
                retention_days=7,
            )
        ),
    )
    assert stricter.detail is TraceDetailPolicy.METADATA
    assert stricter.retention_days == 7
    assert stricter.captures_payload is False

    stricter_system = SystemSettingsDocument(
        revision=0,
        trace=SystemTraceDefaults(
            detail=TraceDetailPolicy.METADATA,
        ),
        safety_limits=SystemSafetyLimits(max_trace_retention_days=14),
    )
    capped = resolve_trace_policy(
        system=stricter_system,
        project=ProjectSettingsDocument(
            trace=TraceSettings(
                detail=TraceDetailPolicy.FULL,
                retention_days=60,
            )
        ),
    )
    assert capped.detail is TraceDetailPolicy.METADATA
    assert capped.retention_days == 14


def test_copy_request_rejects_repeated_fields() -> None:
    """A copy field list must not repeat the same field id."""

    source = uuid4()
    with pytest.raises(ValidationError, match="must not repeat"):
        SettingsCopyRequest(
            source_project_id=source,
            expected_source_revision=0,
            expected_target_revision=0,
            expected_system_revision=0,
            mode=SettingsCopyMode.OVERRIDES_ONLY,
            fields=("routing.max_attempts", "routing.max_attempts"),
        )
    request = SettingsCopyRequest(
        source_project_id=source,
        expected_source_revision=1,
        expected_target_revision=2,
        expected_system_revision=3,
    )
    assert request.mode is SettingsCopyMode.OVERRIDES_ONLY
    assert request.fields is None


def test_cache_scope_catalog_spec_uses_constraint_order() -> None:
    """execution.cache_scope publishes SYSTEM_CONSTRAINED policy and canonical order."""

    by_id = {spec.field_id: spec for spec in SETTINGS_FIELD_CATALOG}
    scope_spec = by_id["execution.cache_scope"]
    assert scope_spec.policy is SettingsFieldPolicy.SYSTEM_CONSTRAINED
    assert scope_spec.constraint_order == CACHE_SCOPE_CONSTRAINT_ORDER
    assert scope_spec.default is CacheScope.ACCOUNT


def test_system_execution_defaults_enforce_threshold_order() -> None:
    """SystemExecutionDefaults rejects fast_accept < similarity via shared validator."""

    valid_equal = SystemExecutionDefaults(
        cache_similarity_threshold=0.90, cache_fast_accept_threshold=0.90
    )
    assert valid_equal.cache_similarity_threshold == 0.90
    assert valid_equal.cache_fast_accept_threshold == 0.90

    with pytest.raises(ValidationError, match="cache_fast_accept_threshold"):
        SystemExecutionDefaults(cache_similarity_threshold=0.95, cache_fast_accept_threshold=0.88)
    with pytest.raises(ValidationError, match="cache_fast_accept_threshold"):
        SystemExecutionDefaults(cache_similarity_threshold=0.98)


@pytest.mark.parametrize(
    "field_name",
    ["qdrant_url", "embedding_base_url", "rerank_base_url", "classifier_base_url"],
)
@pytest.mark.parametrize(
    "attack_url",
    [
        "https://user:pass@qdrant.example.com",
        "http://metadata.google\u3002internal/computeMetadata/v1",
        "http://169.254\u3002169.254/latest/meta-data",
        "http://[64:ff9b::169.254.169.254]/",
        "http://[64:ff9b:1::169.254.169.254]/",
        "http://[2001:0000:4136:e378:8000:63bf:5601:5601]/",
        "http://[fe80::1%eth0]:6333",
        "http://[fe80::1%25eth0]:6333",
        "http://127.0.0.1:6333\r\n",
        "\nhttp://127.0.0.1:6333",
        "http://127.0.0.1:6333\t",
        "http://127.0.0.1:6333\u2028",
        "http://127.0.0.1:6333\u2029",
    ],
)
def test_system_cache_defaults_rejects_sec13_urls_before_stripping(
    field_name: str, attack_url: str
) -> None:
    """SEC-13 URL vectors (including control chars) fail at the settings boundary."""

    with pytest.raises(ValidationError):
        SystemCacheDefaults.model_validate({field_name: attack_url})


def test_system_cache_defaults_normalizes_valid_urls_and_enforces_bounds() -> None:
    """Valid URLs normalize cleanly; blanks become None; invalid types and bounds fail."""

    cfg = SystemCacheDefaults(
        backend=CacheBackendKind.QDRANT,
        qdrant_url="https://qdrant.local:6333/",
        qdrant_collection="custom_cache-1.0",
        retrieval_mode=CacheRetrievalMode.DENSE,
        embedding_backend=EmbeddingBackendKind.TEI,
        embedding_base_url="   ",
        rerank_backend=RerankBackendKind.COHERE_V2,
        rerank_base_url="",
        classifier_backend=ClassifierBackendKind.SYSTEMONE_HTTP,
        classifier_base_url="http://127.0.0.1:8085/",
    )
    assert cfg.qdrant_url == "https://qdrant.local:6333"
    assert cfg.embedding_base_url is None
    assert cfg.rerank_base_url is None
    assert cfg.classifier_base_url == "http://127.0.0.1:8085"

    with pytest.raises(ValidationError):
        SystemCacheDefaults.model_validate({"qdrant_url": 12345})
    with pytest.raises(ValidationError):
        SystemCacheDefaults(qdrant_collection="../bad")
    with pytest.raises(ValidationError):
        SystemCacheDefaults(embedding_dimensions=32)
    with pytest.raises(ValidationError):
        SystemCacheDefaults(vault_revision=-1)


@pytest.mark.parametrize("field_name", ["embedding_model", "rerank_model", "classifier_model"])
@pytest.mark.parametrize(
    "bad_model",
    [
        "model\r\ninjected",
        "\nmodel",
        "model\t",
        " \t ",
        "model\x00name",
        "model\x7fname",
        "model\x80name",
        "model\x85name",
        "model\x9fname",
        "model\u2028name",
        "model\u2029name",
        "a" * 257,
        12345,
    ],
)
def test_system_cache_defaults_rejects_invalid_model_identifiers(
    field_name: str, bad_model: object
) -> None:
    """Model identifiers reject control characters (pre-strip), >256 chars, and non-strings."""

    with pytest.raises(ValidationError):
        SystemCacheDefaults.model_validate({field_name: bad_model})


def test_system_cache_defaults_normalizes_valid_and_blank_model_identifiers() -> None:
    """Valid model IDs up to 256 chars strip cleanly; empty/blank normalize to None."""

    exact_max = "m" * 256
    cfg = SystemCacheDefaults(
        embedding_model="  sentence-transformers/all-MiniLM-L6-v2  ",
        rerank_model="   ",
        classifier_model="",
    )
    assert cfg.embedding_model == "sentence-transformers/all-MiniLM-L6-v2"
    assert cfg.rerank_model is None
    assert cfg.classifier_model is None

    maxed = SystemCacheDefaults(
        embedding_model=exact_max,
        rerank_model=f"  {exact_max}  ",
        classifier_model="typesafe/jev-1.14-20261014",
    )
    assert maxed.embedding_model == exact_max
    assert maxed.rerank_model == exact_max
    assert maxed.classifier_model == "typesafe/jev-1.14-20261014"


@pytest.mark.parametrize(
    ("system_scope", "project_scope", "expected_scope"),
    [
        (CacheScope.PROJECT, None, CacheScope.PROJECT),
        (CacheScope.PROJECT, CacheScope.PROJECT, CacheScope.PROJECT),
        (CacheScope.PROJECT, CacheScope.PROJECT_PRIVATE_WRITE, CacheScope.PROJECT),
        (CacheScope.PROJECT, CacheScope.ACCOUNT, CacheScope.PROJECT),
        (CacheScope.PROJECT_PRIVATE_WRITE, None, CacheScope.PROJECT_PRIVATE_WRITE),
        (CacheScope.PROJECT_PRIVATE_WRITE, CacheScope.PROJECT, CacheScope.PROJECT),
        (
            CacheScope.PROJECT_PRIVATE_WRITE,
            CacheScope.PROJECT_PRIVATE_WRITE,
            CacheScope.PROJECT_PRIVATE_WRITE,
        ),
        (CacheScope.PROJECT_PRIVATE_WRITE, CacheScope.ACCOUNT, CacheScope.PROJECT_PRIVATE_WRITE),
        (CacheScope.ACCOUNT, None, CacheScope.ACCOUNT),
        (CacheScope.ACCOUNT, CacheScope.PROJECT, CacheScope.PROJECT),
        (CacheScope.ACCOUNT, CacheScope.PROJECT_PRIVATE_WRITE, CacheScope.PROJECT_PRIVATE_WRITE),
        (CacheScope.ACCOUNT, CacheScope.ACCOUNT, CacheScope.ACCOUNT),
    ],
)
def test_resolve_cache_policy_enforces_full_scope_narrowing_matrix(
    system_scope: CacheScope,
    project_scope: CacheScope | None,
    expected_scope: CacheScope,
) -> None:
    """Projects may narrow cache_scope below system ceiling, never widen it."""

    policy = resolve_cache_policy(
        system=SystemSettingsDocument(
            revision=1, execution=SystemExecutionDefaults(cache_scope=system_scope)
        ),
        project=ProjectSettingsDocument(execution=ExecutionSettings(cache_scope=project_scope)),
    )
    assert policy.cache_scope is expected_scope


def test_resolve_cache_policy_clamps_inverted_partial_threshold_overrides() -> None:
    """Partial project threshold overrides cannot invert similarity > fast_accept."""

    # System similarity=0.92, project only lowers fast_accept=0.88 -> clamps fast_accept up to 0.92.
    low_fast = resolve_cache_policy(
        system=SystemSettingsDocument(
            revision=1,
            execution=SystemExecutionDefaults(
                cache_similarity_threshold=0.92, cache_fast_accept_threshold=0.96
            ),
        ),
        project=ProjectSettingsDocument(
            execution=ExecutionSettings(cache_fast_accept_threshold=0.88)
        ),
    )
    assert low_fast.cache_similarity_threshold == 0.92
    assert low_fast.cache_fast_accept_threshold == 0.92

    # System fast_accept=0.90, project only raises similarity=0.95 -> clamps fast_accept up to 0.95.
    high_sim = resolve_cache_policy(
        system=SystemSettingsDocument(
            revision=1,
            execution=SystemExecutionDefaults(
                cache_similarity_threshold=0.86, cache_fast_accept_threshold=0.90
            ),
        ),
        project=ProjectSettingsDocument(
            execution=ExecutionSettings(cache_similarity_threshold=0.95)
        ),
    )
    assert high_sim.cache_similarity_threshold == 0.95
    assert high_sim.cache_fast_accept_threshold == 0.95


def test_resolve_cache_policy_honors_runtime_kill_switch_and_system_cache_fields() -> None:
    """Kill switch disables caching; false/zero and system cache fields propagate."""

    system = SystemSettingsDocument(
        revision=2,
        execution=SystemExecutionDefaults(cache_enabled=True, cache_ttl_seconds=600),
        cache=SystemCacheDefaults(
            backend=CacheBackendKind.QDRANT,
            qdrant_url="https://qdrant.local:6333/",
            vault_revision=3,
            lookup_timeout_ms=250,
        ),
    )
    project = ProjectSettingsDocument(
        execution=ExecutionSettings(
            cache_enabled=True,
            cache_ttl_seconds=0,
            fetch_cache_ttl_seconds=0,
            cache_semantic_enabled=True,
        )
    )

    killed = resolve_cache_policy(system=system, project=project, runtime_cache_enabled=False)
    assert killed.cache_enabled is False
    assert killed.vault_revision == 3
    assert killed.qdrant_url == "https://qdrant.local:6333"
    assert killed.lookup_timeout_ms == 250

    enabled = resolve_cache_policy(system=system, project=project, runtime_cache_enabled=True)
    assert enabled.cache_enabled is True
    assert enabled.cache_ttl_seconds == 0
    assert enabled.fetch_cache_ttl_seconds == 0
    assert enabled.cache_semantic_enabled is True


def test_cache_endpoint_origin_and_project_cache_model_overlay() -> None:
    """Origin canonicalization and project model overlay preserve same-origin vault isolation."""

    assert cache_endpoint_origin(None) is None
    assert cache_endpoint_origin("   ") is None
    assert cache_endpoint_origin("ftp://bad.example") is None
    assert cache_endpoint_origin("https://OpenRouter.AI./api/v1") == "https://openrouter.ai:443"
    assert cache_endpoint_origin("http://127.0.0.1/rerank") == "http://127.0.0.1:80"
    assert cache_endpoint_origin("http://[::1]:8080/v1") == "http://[::1]:8080"

    pid = uuid4()
    system = SystemSettingsDocument(
        cache=SystemCacheDefaults(
            rerank_backend=RerankBackendKind.OPENAI_COMPAT,
            rerank_base_url="https://sys.example/v1",
            rerank_model="sys-rr",
            classifier_backend=ClassifierBackendKind.SYSTEMONE_HTTP,
            classifier_base_url="https://sys-clf.example",
            classifier_model="sys-clf",
        )
    )

    # 1. Default all-None project inherits system defaults and leaves *_vault_slot as None.
    inherited = resolve_cache_policy(
        system=system, project=ProjectSettingsDocument(), project_id=pid
    )
    assert inherited.rerank_backend is RerankBackendKind.OPENAI_COMPAT
    assert inherited.rerank_base_url == "https://sys.example/v1"
    assert inherited.rerank_vault_slot is None
    assert inherited.classifier_vault_slot is None

    # 2. Exact same-origin match resolves project vault slots (including default OpenRouter URL).
    matched_doc = ProjectSettingsDocument(
        cache_models=ProjectCacheModelOverrides(
            rerank_backend=RerankBackendKind.OPENAI_COMPAT,
            rerank_base_url="https://proj.example/v1",
            rerank_model="proj-rr",
            classifier_backend=ClassifierBackendKind.SYSTEMONE_HTTP,
            classifier_base_url=None,
            classifier_model="typesafe/jev-1.14",
        ),
        cache_models_vault_revision=4,
        cache_models_rerank_vault_origin="https://proj.example:443",
        cache_models_classifier_vault_origin="https://openrouter.ai:443",
    )
    matched = resolve_cache_policy(system=system, project=matched_doc, project_id=pid)
    assert matched.rerank_vault_slot == f"cache.project.{pid}.rerank.r4"
    assert matched.classifier_vault_slot == f"cache.project.{pid}.classifier.r4"

    # 3. Missing project_id -> keyless "" sentinel (never falls back to system secret).
    no_pid = resolve_cache_policy(system=system, project=matched_doc, project_id=None)
    assert no_pid.rerank_vault_slot == ""
    assert no_pid.classifier_vault_slot == ""

    # 4. Origin mismatch or disabled/heuristic overrides -> keyless "" sentinel.
    mismatched_doc = ProjectSettingsDocument(
        cache_models=ProjectCacheModelOverrides(
            rerank_backend=RerankBackendKind.OPENAI_COMPAT,
            rerank_base_url="https://other.example/v1",
            classifier_backend=ClassifierBackendKind.HEURISTIC,
        ),
        cache_models_vault_revision=2,
        cache_models_rerank_vault_origin="https://proj.example:443",
        cache_models_classifier_vault_origin="https://openrouter.ai:443",
    )
    mismatched = resolve_cache_policy(system=system, project=mismatched_doc, project_id=pid)
    assert mismatched.rerank_vault_slot == ""
    assert mismatched.classifier_vault_slot == ""

    disabled_rr = ProjectSettingsDocument(
        cache_models=ProjectCacheModelOverrides(
            rerank_backend=RerankBackendKind.NONE,
            rerank_base_url="https://proj.example/v1",
        ),
        cache_models_vault_revision=2,
        cache_models_rerank_vault_origin="https://proj.example:443",
    )
    assert (
        resolve_cache_policy(system=system, project=disabled_rr, project_id=pid).rerank_vault_slot
        == ""
    )
