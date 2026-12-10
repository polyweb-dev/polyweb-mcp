"""Typed P03 settings catalog and write-contract validation."""

from __future__ import annotations

from uuid import uuid4

import pytest
from pydantic import ValidationError

from polyweb.models.cache import CacheScope
from polyweb.models.contracts import FallbackPolicy
from polyweb.models.projects import (
    TRACE_DETAIL_CONSTRAINT_ORDER,
    ExecutionSettings,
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


def test_resolve_cache_policy_enforces_system_scope_ceiling() -> None:
    """Projects may narrow cache_scope below system ceiling, never widen it."""

    strict_system = SystemSettingsDocument(
        revision=0,
        execution=SystemExecutionDefaults(cache_scope=CacheScope.PROJECT),
    )
    widening = resolve_cache_policy(
        system=strict_system,
        project=ProjectSettingsDocument(
            execution=ExecutionSettings(cache_scope=CacheScope.ACCOUNT),
        ),
    )
    assert widening.cache_scope is CacheScope.PROJECT

    account_system = SystemSettingsDocument(
        revision=0,
        execution=SystemExecutionDefaults(cache_scope=CacheScope.ACCOUNT),
    )
    narrowed = resolve_cache_policy(
        system=account_system,
        project=ProjectSettingsDocument(
            execution=ExecutionSettings(cache_scope=CacheScope.PROJECT_PRIVATE_WRITE),
        ),
    )
    assert narrowed.cache_scope is CacheScope.PROJECT_PRIVATE_WRITE
