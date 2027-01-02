"""Transport-neutral P03 settings resolution rules."""

from __future__ import annotations

from uuid import uuid4

import pytest

from polyweb.configuration.config import Settings
from polyweb.models.cache import (
    CacheBackendKind,
    CacheRetrievalMode,
    CacheScope,
    ClassifierBackendKind,
    EmbeddingBackendKind,
    RerankBackendKind,
)
from polyweb.models.contracts import FallbackPolicy
from polyweb.models.projects import (
    ExecutionSettings,
    ProjectCacheModelOverrides,
    ProjectSettingsDocument,
    RoutingSettings,
    SettingsProvenance,
    SettingsScope,
)
from polyweb.models.settings import (
    ProjectSettingsUpdate,
    SystemCacheDefaults,
    SystemExecutionDefaults,
    SystemRoutingDefaults,
    SystemSafetyLimits,
    SystemSettingsDocument,
    resolve_cache_policy,
    resolve_trace_policy,
)
from polyweb.persistence.settings import StoredSettings
from polyweb.services.settings import (
    SettingsCorrupt,
    SettingsService,
    _cache_slot_origin,
    _next_system_cache,
    _project_document,
    _stored_raw_cache_origin,
    _system_document,
    project_cache_policy_from_stored,
    resolve_effective_cache_policy,
    resolve_settings,
)


def test_legacy_routing_fields_are_stripped_for_versions_one_and_two() -> None:
    for version in (1, 2):
        stored = StoredSettings(
            namespace="projects",
            schema_version=version,
            document={
                "routing": {
                    "preferred_providers": ["exa"],
                    "cost_optimization_preset": "free_first",
                    "fallback_policy": "first_only",
                    "max_attempts": 5,
                }
            },
            revision=1,
        )
        for document in (_project_document(stored), _system_document(stored)[0]):
            assert document.routing.fallback_policy == FallbackPolicy.FIRST_ONLY
            assert document.routing.max_attempts == 5
            assert "preferred_providers" not in document.routing.model_dump()
            assert "cost_optimization_preset" not in document.routing.model_dump()


def test_resolution_records_defaults_overrides_false_zero_and_constraints() -> None:
    """Resolution applies defaults, then overrides, then safety ceilings."""

    project_id = uuid4()
    system = SystemSettingsDocument(
        routing=SystemRoutingDefaults(
            max_attempts=4,
        ),
        execution=SystemExecutionDefaults(
            cache_enabled=True,
            default_timeout_seconds=50.0,
            max_fanout_concurrency=5,
            cache_ttl_seconds=60,
        ),
        safety_limits=SystemSafetyLimits(
            max_timeout_seconds=60.0,
            max_fanout_concurrency=6,
        ),
        revision=2,
    )
    project = ProjectSettingsDocument(
        routing=RoutingSettings(
            fallback_policy=FallbackPolicy.FIRST_ONLY,
            max_attempts=5,
        ),
        execution=ExecutionSettings(
            cache_enabled=False,
            default_timeout_seconds=120.0,
            max_fanout_concurrency=15,
            cache_ttl_seconds=0,
        ),
        revision=3,
    )

    resolution = resolve_settings(
        system=system,
        system_revision=2,
        project=project,
        project_revision=3,
        project_id=project_id,
    )

    assert resolution.system_revision == 2
    assert resolution.project_revision == 3
    assert resolution.project_id == project_id
    assert resolution.provenance_by_field["routing.fallback_policy"] is (
        SettingsProvenance.PROJECT_OVERRIDE
    )
    assert resolution.provenance_by_field["execution.cache_enabled"] is (
        SettingsProvenance.PROJECT_OVERRIDE
    )
    assert resolution.provenance_by_field["execution.default_timeout_seconds"] is (
        SettingsProvenance.SYSTEM_CONSTRAINED
    )
    assert resolution.provenance_by_field["execution.max_fanout_concurrency"] is (
        SettingsProvenance.SYSTEM_CONSTRAINED
    )

    assert resolution.effective_settings["routing.fallback_policy"] == (
        FallbackPolicy.FIRST_ONLY.value
    )
    assert resolution.effective_settings["execution.cache_enabled"] is False
    assert resolution.effective_settings["execution.cache_ttl_seconds"] == 0
    assert resolution.effective_settings["execution.default_timeout_seconds"] == 60.0
    assert resolution.effective_settings["execution.max_fanout_concurrency"] == 6

    timeout = resolution.fields["execution.default_timeout_seconds"]
    assert timeout.system_default == 50.0
    assert timeout.project_override == 120.0
    assert timeout.system_safety_limit == 60.0
    assert timeout.constraint_applied is True
    assert timeout.source_scope is SettingsScope.SYSTEM
    assert timeout.override_allowed is True
    assert timeout.is_null is False

    fanout = resolution.fields["execution.max_fanout_concurrency"]
    assert fanout.system_default == 5
    assert fanout.project_override == 15
    assert fanout.system_safety_limit == 6
    assert fanout.constraint_applied is True

    system_only = resolution.fields["system.max_timeout_seconds"]
    assert system_only.effective_value == 60.0
    assert system_only.override_allowed is False
    assert system_only.provenance is SettingsProvenance.SYSTEM_DEFAULT

    assert resolution.overrides == {
        "routing.fallback_policy": FallbackPolicy.FIRST_ONLY.value,
        "routing.max_attempts": 5,
        "execution.cache_enabled": False,
        "execution.default_timeout_seconds": 120.0,
        "execution.max_fanout_concurrency": 15,
        "execution.cache_ttl_seconds": 0,
    }


def test_resolution_without_stored_documents_uses_catalog_defaults() -> None:
    """Revision zero means the documented catalog defaults are effective."""

    resolution = resolve_settings(
        system=SystemSettingsDocument(revision=0),
        system_revision=0,
        project=ProjectSettingsDocument(),
        project_revision=0,
        project_id=uuid4(),
    )

    assert resolution.system_revision == 0
    assert resolution.project_revision == 0
    assert resolution.schema_version == 4
    assert resolution.effective_settings == {
        "routing.fallback_policy": FallbackPolicy.CHAINED.value,
        "routing.max_attempts": 3,
        "execution.cache_enabled": True,
        "execution.default_timeout_seconds": 30.0,
        "execution.max_fanout_concurrency": 5,
        "execution.cache_ttl_seconds": 300,
        "execution.fetch_cache_ttl_seconds": 3600,
        "execution.cache_scope": CacheScope.ACCOUNT.value,
        "execution.cache_semantic_enabled": False,
        "execution.cache_similarity_threshold": 0.86,
        "execution.cache_fast_accept_threshold": 0.96,
        "execution.cache_rerank_verify": True,
        "execution.cache_rerank_threshold": 0.90,
        "execution.cache_ttl_dynamic_seconds": 180,
        "execution.cache_ttl_evergreen_seconds": 604800,
        "execution.scrapecreators_max_credits_per_call": 1,
        "execution.scrapecreators_multi_credit_enabled": False,
        "execution.scrapecreators_paid_transcript_enabled": False,
        "execution.scrapecreators_upstream_cache_enabled": False,
        "execution.scrapecreators_fetch_cache_ttl_seconds": 604800,
        "trace.detail": "full",
        "trace.retention_days": None,
        "system.max_timeout_seconds": 300.0,
        "system.max_fanout_concurrency": 20,
        "system.max_trace_retention_days": 365,
        "cache.backend": CacheBackendKind.SQLITE.value,
        "cache.qdrant_url": None,
        "cache.qdrant_collection": "polyweb_semantic_cache",
        "cache.retrieval_mode": CacheRetrievalMode.HYBRID.value,
        "cache.embedding_backend": EmbeddingBackendKind.NONE.value,
        "cache.embedding_base_url": None,
        "cache.embedding_model": None,
        "cache.embedding_dimensions": 512,
        "cache.rerank_backend": RerankBackendKind.NONE.value,
        "cache.rerank_base_url": None,
        "cache.rerank_model": None,
        "cache.classifier_backend": ClassifierBackendKind.HEURISTIC.value,
        "cache.classifier_base_url": None,
        "cache.classifier_model": None,
        "cache.lookup_timeout_ms": 500,
        "cache.max_cache_bytes": 536_870_912,
        "cache.max_entries": 50_000,
        "cache.cleanup_interval_seconds": 300,
    }
    assert set(resolution.provenance_by_field.values()) == {SettingsProvenance.SYSTEM_DEFAULT}
    assert all(field.constraint_applied is False for field in resolution.fields.values())
    assert all(
        field.override_allowed is False
        for field in resolution.fields.values()
        if field.field_name.startswith(("system.", "cache."))
    )
    assert resolution.overrides == {}


def test_project_override_resolves_against_catalog_when_no_system_row_exists() -> None:
    """A project override works before any system settings document is written."""

    resolution = resolve_settings(
        system=SystemSettingsDocument(revision=0),
        system_revision=0,
        project=ProjectSettingsDocument(
            execution=ExecutionSettings(cache_enabled=False),
            revision=1,
        ),
        project_revision=1,
        project_id=uuid4(),
    )

    assert resolution.system_revision == 0
    assert resolution.project_revision == 1
    assert resolution.effective_settings["execution.cache_enabled"] is False
    assert resolution.effective_settings["execution.default_timeout_seconds"] == 30.0
    assert resolution.effective_settings["routing.max_attempts"] == 3
    assert resolution.provenance_by_field["execution.cache_enabled"] is (
        SettingsProvenance.PROJECT_OVERRIDE
    )
    assert resolution.provenance_by_field["routing.max_attempts"] is (
        SettingsProvenance.SYSTEM_DEFAULT
    )
    assert resolution.overrides == {"execution.cache_enabled": False}


def test_version_one_trace_documents_upgrade_without_old_controls() -> None:
    system_stored = StoredSettings(
        namespace="projects",
        schema_version=1,
        revision=4,
        document={
            "trace": {
                "detail": "full",
                "sampling_rate": 0,
                "payload_redaction": "strict",
                "retention_days": 30,
            }
        },
    )
    project_stored = StoredSettings(
        namespace="projects",
        schema_version=1,
        revision=3,
        document={"trace": {"sampling_rate": 0, "payload_redaction": "strict"}},
    )
    system, _ = _system_document(system_stored)
    project = _project_document(project_stored)
    result = resolve_settings(
        system=system,
        system_revision=4,
        project=project,
        project_revision=3,
        project_id=uuid4(),
    )
    assert result.effective_settings["trace.detail"] == "full"
    assert result.effective_settings["trace.retention_days"] is None
    assert "trace.sampling_rate" not in result.fields
    assert "trace.payload_redaction" not in result.fields
    assert system_stored.document["trace"]["sampling_rate"] == 0
    default_system, _ = _system_document(
        StoredSettings(
            namespace="projects",
            schema_version=1,
            revision=1,
            document={"trace": {"sampling_rate": 0, "payload_redaction": "strict"}},
        )
    )
    assert default_system.trace.detail.value == "full"

    explicit = _project_document(
        StoredSettings(
            namespace="projects",
            schema_version=1,
            revision=3,
            document={"trace": {"retention_days": 45, "payload_redaction": "strict"}},
        )
    )
    assert explicit.trace.retention_days == 45


def test_legacy_system_metadata_default_upgrades_but_project_override_survives() -> None:
    legacy = SystemSettingsDocument().model_dump(mode="json", exclude={"revision"})
    legacy["trace"] = {
        "detail": "metadata",
        "sampling_rate": 1.0,
        "payload_redaction": "standard",
        "retention_days": 30,
    }
    system, revision = _system_document(
        StoredSettings(namespace="projects", schema_version=1, revision=4, document=legacy)
    )
    inherited = _project_document(None)
    explicit = _project_document(
        StoredSettings(
            namespace="projects",
            schema_version=1,
            revision=2,
            document={"trace": {"detail": "metadata"}},
        )
    )
    for project, expected in ((inherited, "full"), (explicit, "metadata")):
        resolution = resolve_settings(
            system=system,
            system_revision=revision,
            project=project,
            project_revision=project.revision,
            project_id=uuid4(),
        )
        assert resolution.effective_settings["trace.detail"] == expected
        assert resolve_trace_policy(system=system, project=project).detail == expected

    current, _ = _system_document(
        StoredSettings(
            namespace="projects",
            schema_version=3,
            revision=5,
            document={"trace": {"detail": "metadata"}},
        )
    )
    assert resolve_trace_policy(system=current, project=inherited).detail == "metadata"


def test_v3_documents_upgrade_losslessly_and_idempotently_to_v4() -> None:
    """Persisted v3 system and project docs preserve v3 values and fill v4 defaults."""

    v3_system_payload = {
        "routing": {"fallback_policy": "first_only", "max_attempts": 4},
        "execution": {
            "cache_enabled": True,
            "default_timeout_seconds": 45.0,
            "max_fanout_concurrency": 6,
            "cache_ttl_seconds": 600,
        },
        "trace": {"detail": "metadata"},
        "safety_limits": {
            "max_timeout_seconds": 120.0,
            "max_fanout_concurrency": 8,
            "max_trace_retention_days": 90,
        },
    }
    v3_system_stored = StoredSettings(
        namespace="projects", schema_version=3, revision=5, document=v3_system_payload
    )
    upgraded_sys, rev = _system_document(v3_system_stored)
    assert rev == 5
    assert upgraded_sys.routing.fallback_policy is FallbackPolicy.FIRST_ONLY
    assert upgraded_sys.routing.max_attempts == 4
    assert upgraded_sys.execution.cache_ttl_seconds == 600
    assert upgraded_sys.execution.fetch_cache_ttl_seconds == 3600
    assert upgraded_sys.execution.cache_scope is CacheScope.ACCOUNT
    assert upgraded_sys.execution.cache_semantic_enabled is False
    assert upgraded_sys.cache.backend is CacheBackendKind.SQLITE
    assert upgraded_sys.cache.vault_revision == 0
    assert "cache" not in v3_system_payload  # input dict not mutated

    # Idempotency: re-reading serialized v4 document produces identical result.
    reparsed_sys, _ = _system_document(
        StoredSettings(
            namespace="projects",
            schema_version=4,
            revision=5,
            document=upgraded_sys.model_dump(mode="json", exclude={"revision"}),
        )
    )
    assert reparsed_sys == upgraded_sys

    v3_project_stored = StoredSettings(
        namespace="projects",
        schema_version=3,
        revision=2,
        document={"execution": {"cache_ttl_seconds": 120, "cache_enabled": False}},
    )
    upgraded_prj = _project_document(v3_project_stored)
    assert upgraded_prj.execution.cache_ttl_seconds == 120
    assert upgraded_prj.execution.cache_enabled is False
    assert upgraded_prj.execution.cache_scope is None
    assert upgraded_prj.execution.fetch_cache_ttl_seconds is None

    reparsed_prj = _project_document(
        StoredSettings(
            namespace="projects",
            schema_version=4,
            revision=2,
            document=upgraded_prj.model_dump(mode="json", exclude={"revision"}, exclude_none=True),
        )
    )
    assert reparsed_prj == upgraded_prj


@pytest.mark.parametrize("bad_version", [0, -1, 5, 99])
def test_unsupported_schema_versions_are_rejected(bad_version: int) -> None:
    """Unknown or future schema versions raise SettingsCorrupt on system and project docs."""

    stored = StoredSettings(
        namespace="projects", schema_version=bad_version, revision=1, document={}
    )
    with pytest.raises(SettingsCorrupt, match="unsupported schema"):
        _system_document(stored)
    with pytest.raises(SettingsCorrupt, match="unsupported schema"):
        _project_document(stored)


def test_corrupted_v4_cache_settings_raise_settings_corrupt() -> None:
    """Stored v4 docs with SSRF endpoint URLs or inverted thresholds fail closed."""

    ssrf_stored = StoredSettings(
        namespace="projects",
        schema_version=4,
        revision=1,
        document={"cache": {"qdrant_url": "http://169.254.169.254/latest/meta-data"}},
    )
    with pytest.raises(SettingsCorrupt, match="invalid"):
        _system_document(ssrf_stored)

    inverted_stored = StoredSettings(
        namespace="projects",
        schema_version=4,
        revision=1,
        document={
            "execution": {
                "cache_similarity_threshold": 0.95,
                "cache_fast_accept_threshold": 0.85,
            }
        },
    )
    with pytest.raises(SettingsCorrupt, match="invalid"):
        _system_document(inverted_stored)


@pytest.mark.parametrize(
    ("system_scope", "project_scope", "expected_scope", "expected_provenance", "constrained"),
    [
        (CacheScope.PROJECT, None, "project", SettingsProvenance.SYSTEM_DEFAULT, False),
        (
            CacheScope.PROJECT,
            CacheScope.PROJECT,
            "project",
            SettingsProvenance.PROJECT_OVERRIDE,
            False,
        ),
        (
            CacheScope.PROJECT,
            CacheScope.PROJECT_PRIVATE_WRITE,
            "project",
            SettingsProvenance.SYSTEM_CONSTRAINED,
            True,
        ),
        (
            CacheScope.PROJECT,
            CacheScope.ACCOUNT,
            "project",
            SettingsProvenance.SYSTEM_CONSTRAINED,
            True,
        ),
        (
            CacheScope.PROJECT_PRIVATE_WRITE,
            None,
            "project_private_write",
            SettingsProvenance.SYSTEM_DEFAULT,
            False,
        ),
        (
            CacheScope.PROJECT_PRIVATE_WRITE,
            CacheScope.PROJECT,
            "project",
            SettingsProvenance.PROJECT_OVERRIDE,
            False,
        ),
        (
            CacheScope.PROJECT_PRIVATE_WRITE,
            CacheScope.PROJECT_PRIVATE_WRITE,
            "project_private_write",
            SettingsProvenance.PROJECT_OVERRIDE,
            False,
        ),
        (
            CacheScope.PROJECT_PRIVATE_WRITE,
            CacheScope.ACCOUNT,
            "project_private_write",
            SettingsProvenance.SYSTEM_CONSTRAINED,
            True,
        ),
        (CacheScope.ACCOUNT, None, "account", SettingsProvenance.SYSTEM_DEFAULT, False),
        (
            CacheScope.ACCOUNT,
            CacheScope.PROJECT,
            "project",
            SettingsProvenance.PROJECT_OVERRIDE,
            False,
        ),
        (
            CacheScope.ACCOUNT,
            CacheScope.PROJECT_PRIVATE_WRITE,
            "project_private_write",
            SettingsProvenance.PROJECT_OVERRIDE,
            False,
        ),
        (
            CacheScope.ACCOUNT,
            CacheScope.ACCOUNT,
            "account",
            SettingsProvenance.PROJECT_OVERRIDE,
            False,
        ),
    ],
)
def test_resolve_settings_enforces_cache_scope_narrowing_matrix(
    system_scope: CacheScope,
    project_scope: CacheScope | None,
    expected_scope: str,
    expected_provenance: SettingsProvenance,
    constrained: bool,
) -> None:
    """resolve_settings records exact scope, provenance, safety limit, and constraint flag."""

    res = resolve_settings(
        system=SystemSettingsDocument(
            revision=1, execution=SystemExecutionDefaults(cache_scope=system_scope)
        ),
        system_revision=1,
        project=ProjectSettingsDocument(
            revision=1, execution=ExecutionSettings(cache_scope=project_scope)
        ),
        project_revision=1,
        project_id=uuid4(),
    )
    field = res.fields["execution.cache_scope"]
    assert res.effective_settings["execution.cache_scope"] == expected_scope
    assert field.provenance is expected_provenance
    assert field.constraint_applied is constrained
    assert field.system_safety_limit == system_scope.value


def test_resolve_effective_cache_policy_and_from_stored_respect_kill_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Effective cache policy honors Settings.cache_enabled and partial overrides."""

    system = SystemSettingsDocument(
        revision=2,
        execution=SystemExecutionDefaults(
            cache_enabled=True,
            cache_scope=CacheScope.PROJECT_PRIVATE_WRITE,
            cache_similarity_threshold=0.92,
            cache_fast_accept_threshold=0.96,
        ),
    )
    project = ProjectSettingsDocument(
        revision=1,
        execution=ExecutionSettings(
            cache_enabled=True,
            cache_scope=CacheScope.ACCOUNT,
            cache_fast_accept_threshold=0.88,
        ),
    )

    killed = resolve_effective_cache_policy(
        system=system,
        project=project,
        runtime_settings=Settings(cache_enabled=False),
    )
    assert killed.cache_enabled is False
    assert killed.cache_scope is CacheScope.PROJECT_PRIVATE_WRITE
    assert killed.cache_similarity_threshold == 0.92
    assert killed.cache_fast_accept_threshold == 0.92

    monkeypatch.setattr(
        "polyweb.services.settings.get_settings",
        lambda: Settings(cache_enabled=False),
    )
    from_stored_killed = project_cache_policy_from_stored(
        StoredSettings(
            namespace="projects",
            schema_version=3,
            revision=1,
            document={"execution": {"cache_enabled": True}},
        ),
        StoredSettings(
            namespace="projects",
            schema_version=3,
            revision=1,
            document={"execution": {"cache_enabled": True, "cache_ttl_seconds": 120}},
        ),
    )
    assert from_stored_killed.cache_enabled is False
    assert from_stored_killed.cache_ttl_seconds == 120

    monkeypatch.setattr(
        "polyweb.services.settings.get_settings",
        lambda: Settings(cache_enabled=True),
    )
    from_stored_enabled = project_cache_policy_from_stored(None, None)
    assert from_stored_enabled.cache_enabled is True
    assert from_stored_enabled.cache_scope is CacheScope.ACCOUNT


def test_resolve_settings_reconciles_partial_threshold_overrides_with_cache_policy() -> None:
    """resolve_settings matches resolve_cache_policy on both partial-override directions."""

    # Direction A: system (0.92, 0.96) + project override fast_accept=0.88 -> clamped to 0.92.
    sys_a = SystemSettingsDocument(
        revision=1,
        execution=SystemExecutionDefaults(
            cache_similarity_threshold=0.92,
            cache_fast_accept_threshold=0.96,
        ),
    )
    prj_a = ProjectSettingsDocument(
        revision=1,
        execution=ExecutionSettings(cache_fast_accept_threshold=0.88),
    )
    res_a = resolve_settings(
        system=sys_a,
        system_revision=1,
        project=prj_a,
        project_revision=1,
        project_id=uuid4(),
    )
    pol_a = resolve_cache_policy(system=sys_a, project=prj_a)
    assert res_a.effective_settings["execution.cache_similarity_threshold"] == 0.92
    assert (
        res_a.effective_settings["execution.cache_fast_accept_threshold"]
        == pol_a.cache_fast_accept_threshold
        == 0.92
    )
    fast_a = res_a.fields["execution.cache_fast_accept_threshold"]
    assert fast_a.effective_value == 0.92
    assert fast_a.project_override == 0.88
    assert fast_a.system_default == 0.96
    assert fast_a.provenance is SettingsProvenance.SYSTEM_CONSTRAINED
    assert fast_a.source_scope is SettingsScope.SYSTEM
    assert fast_a.constraint_applied is True
    assert res_a.provenance_by_field["execution.cache_fast_accept_threshold"] is (
        SettingsProvenance.SYSTEM_CONSTRAINED
    )
    assert res_a.overrides["execution.cache_fast_accept_threshold"] == 0.88

    # Direction B: system (0.86, 0.90) + project override similarity=0.95 -> lifted to 0.95.
    sys_b = SystemSettingsDocument(
        revision=1,
        execution=SystemExecutionDefaults(
            cache_similarity_threshold=0.86,
            cache_fast_accept_threshold=0.90,
        ),
    )
    prj_b = ProjectSettingsDocument(
        revision=1,
        execution=ExecutionSettings(cache_similarity_threshold=0.95),
    )
    res_b = resolve_settings(
        system=sys_b,
        system_revision=1,
        project=prj_b,
        project_revision=1,
        project_id=uuid4(),
    )
    pol_b = resolve_cache_policy(system=sys_b, project=prj_b)
    assert res_b.effective_settings["execution.cache_similarity_threshold"] == 0.95
    assert (
        res_b.effective_settings["execution.cache_fast_accept_threshold"]
        == pol_b.cache_fast_accept_threshold
        == 0.95
    )
    fast_b = res_b.fields["execution.cache_fast_accept_threshold"]
    assert fast_b.effective_value == 0.95
    assert fast_b.project_override is None
    assert fast_b.system_default == 0.90
    assert fast_b.provenance is SettingsProvenance.PROJECT_OVERRIDE
    assert fast_b.source_scope is SettingsScope.PROJECT
    assert fast_b.constraint_applied is False
    assert res_b.provenance_by_field["execution.cache_fast_accept_threshold"] is (
        SettingsProvenance.PROJECT_OVERRIDE
    )
    assert "execution.cache_fast_accept_threshold" not in res_b.overrides
    assert res_b.overrides["execution.cache_similarity_threshold"] == 0.95


def test_next_system_cache_recovers_monotonic_vault_revision_from_corrupt_stored_doc() -> None:
    """When current is None (corrupt doc), valid non-negative int vault_revision survives."""

    valid_current = SystemSettingsDocument(revision=2, cache=SystemCacheDefaults(vault_revision=4))
    kept, prev = _next_system_cache(
        valid_current,
        None,
        SystemCacheDefaults(vault_revision=999),
        bump_vault_revision=False,
    )
    assert (kept.vault_revision, prev) == (4, 4)

    bumped, prev_b = _next_system_cache(
        valid_current,
        None,
        SystemCacheDefaults(vault_revision=0),
        bump_vault_revision=True,
    )
    assert (bumped.vault_revision, prev_b) == (5, 4)

    corrupt_stored = StoredSettings(
        namespace="projects",
        schema_version=4,
        revision=3,
        document={"routing": {"max_attempts": 999}, "cache": {"vault_revision": 2}},
    )
    repaired_keep, prev_keep = _next_system_cache(
        None, corrupt_stored, SystemCacheDefaults(), bump_vault_revision=False
    )
    assert (repaired_keep.vault_revision, prev_keep) == (2, 2)

    repaired_bump, prev_bump = _next_system_cache(
        None, corrupt_stored, SystemCacheDefaults(), bump_vault_revision=True
    )
    assert (repaired_bump.vault_revision, prev_bump) == (3, 2)

    # Zero is valid; bool, negative, non-int, non-dict cache, or missing stored fall back to 0.
    zero_stored = StoredSettings(
        namespace="projects",
        schema_version=4,
        revision=1,
        document={"cache": {"vault_revision": 0}},
    )
    assert (
        _next_system_cache(None, zero_stored, SystemCacheDefaults(), bump_vault_revision=True)[
            0
        ].vault_revision
        == 1
    )

    for bad_doc in (
        {},
        {"cache": "bad"},
        {"cache": {"vault_revision": True}},
        {"cache": {"vault_revision": False}},
        {"cache": {"vault_revision": -1}},
        {"cache": {"vault_revision": "2"}},
        {"cache": {"vault_revision": 2.5}},
    ):
        bad_stored = StoredSettings(
            namespace="projects", schema_version=4, revision=1, document=bad_doc
        )
        res, prev_bad = _next_system_cache(
            None, bad_stored, SystemCacheDefaults(), bump_vault_revision=False
        )
        assert (res.vault_revision, prev_bad) == (0, 0)

    res_none, prev_none = _next_system_cache(
        None, None, SystemCacheDefaults(), bump_vault_revision=True
    )
    assert (res_none.vault_revision, prev_none) == (1, 0)


def test_apply_project_update_preserves_cache_models_and_vault_metadata() -> None:
    """Generic project settings updates must retain cache_models and server-owned vault fields."""

    overrides = ProjectCacheModelOverrides(
        rerank_backend=RerankBackendKind.OPENAI_COMPAT,
        rerank_base_url="https://proj.example/v1",
        rerank_model="mongodb/rerank-3-lite",
        classifier_backend=ClassifierBackendKind.SYSTEMONE_HTTP,
        classifier_base_url="https://clf.example",
        classifier_model="typesafe/jev-1.14",
    )
    current = ProjectSettingsDocument(
        revision=5,
        cache_models=overrides,
        cache_models_vault_revision=3,
        cache_models_rerank_vault_origin="https://proj.example:443",
        cache_models_classifier_vault_origin="https://clf.example:443",
    )
    updated = SettingsService._apply_project_update(
        current,
        ProjectSettingsUpdate(
            expected_revision=5,
            execution=ExecutionSettings(cache_ttl_seconds=900),
        ),
    )
    assert updated.execution.cache_ttl_seconds == 900
    assert updated.cache_models == overrides
    assert updated.cache_models_vault_revision == 3
    assert updated.cache_models_rerank_vault_origin == "https://proj.example:443"
    assert updated.cache_models_classifier_vault_origin == "https://clf.example:443"


def test_classifier_slot_origin_tracks_gemini_and_openrouter_defaults() -> None:
    """Classifier origin guard distinguishes OpenRouter vs Gemini defaults and same-origin."""
    gem_default = SystemCacheDefaults(classifier_backend=ClassifierBackendKind.GEMINI)
    gem_explicit = SystemCacheDefaults(
        classifier_backend=ClassifierBackendKind.GEMINI,
        classifier_base_url="https://generativelanguage.googleapis.com/v1beta",
    )
    jev_default = SystemCacheDefaults(classifier_backend=ClassifierBackendKind.SYSTEMONE_HTTP)
    assert _cache_slot_origin(gem_default, "classifier") == (
        "https://generativelanguage.googleapis.com:443"
    )
    assert _cache_slot_origin(gem_default, "classifier") == _cache_slot_origin(
        gem_explicit, "classifier"
    )
    assert _cache_slot_origin(jev_default, "classifier") == "https://openrouter.ai:443"
    assert _cache_slot_origin(gem_default, "classifier") != _cache_slot_origin(
        jev_default, "classifier"
    )

    for doc, expected in (
        (
            {"cache": {"classifier_backend": "gemini"}},
            (True, "https://generativelanguage.googleapis.com:443"),
        ),
        ({"cache": {"classifier_backend": "systemone_http"}}, (True, "https://openrouter.ai:443")),
        ({"cache": {}}, (True, "https://openrouter.ai:443")),
        ({"cache": {"classifier_backend": "bogus"}}, (False, None)),
        ({"cache": {"classifier_backend": 123}}, (False, None)),
    ):
        stored = StoredSettings(namespace="system", schema_version=4, revision=1, document=doc)
        assert _stored_raw_cache_origin(stored, "classifier") == expected
