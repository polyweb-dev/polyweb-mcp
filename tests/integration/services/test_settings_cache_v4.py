"""Integration tests for Settings v4 cache policy, v3->v4 migration, and atomic CAS hooks."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.configuration.config import Settings
from polyweb.models.cache import CacheBackendKind, CacheScope
from polyweb.models.projects import (
    ExecutionSettings,
    PermissionAction,
    ProjectCreate,
    ProjectSettingsDocument,
    SettingsProvenance,
    SettingsScope,
)
from polyweb.models.settings import (
    COPY_FIELD_SYSTEM_ONLY,
    SETTINGS_NAMESPACE,
    SETTINGS_SCHEMA_VERSION,
    ProjectSettingsUpdate,
    SettingsCopyMode,
    SettingsCopyRequest,
    SystemCacheDefaults,
    SystemExecutionDefaults,
    SystemSettingsDocument,
    SystemSettingsUpdate,
)
from polyweb.persistence.audit import AuditRepository
from polyweb.persistence.settings import ProjectSettingsRepository, SystemSettingsRepository
from polyweb.services.authorization import (
    AuthorizationDenied,
    ScopedAuthorizationService,
    human_principal,
)
from polyweb.services.projects import ProjectService
from polyweb.services.settings import (
    _RESOLUTION_CACHE,
    SettingsConflict,
    SettingsNotFound,
    SettingsRevisionConflict,
    SettingsService,
    SettingsValidationError,
    project_cache_policy_in_session,
)
from tests.fixtures.alpha_fixtures import bootstrap_fresh_alpha
from tests.fixtures.auth import create_temp_user, temp_email, temp_principal


@pytest.mark.asyncio
async def test_v3_rows_migrate_on_read_and_write_v4_to_sqlite(tmp_path: Path) -> None:
    """Persisted v3 system/project rows read cleanly and write back as schema_version=4."""

    boot = await bootstrap_fresh_alpha(tmp_path / "settings-v3-to-v4.db")
    try:
        admin = temp_principal(boot.admin_user)
        project_id = boot.default_project.id
        service = SettingsService(boot.repository)

        # Seed genuine v3 documents directly in SQLite.
        async with boot.repository.session() as session:
            assert await SystemSettingsRepository(session).compare_and_set(
                namespace=SETTINGS_NAMESPACE,
                schema_version=3,
                document={
                    "routing": {"fallback_policy": "chained", "max_attempts": 4},
                    "execution": {
                        "cache_enabled": True,
                        "default_timeout_seconds": 45.0,
                        "max_fanout_concurrency": 6,
                        "cache_ttl_seconds": 420,
                    },
                    "trace": {"detail": "full"},
                    "safety_limits": {
                        "max_timeout_seconds": 120.0,
                        "max_fanout_concurrency": 10,
                        "max_trace_retention_days": 90,
                    },
                },
                expected_revision=0,
            )
            assert await ProjectSettingsRepository(session).compare_and_set(
                project_id=project_id,
                namespace=SETTINGS_NAMESPACE,
                schema_version=3,
                overrides={"execution": {"cache_ttl_seconds": 150}},
                expected_revision=0,
            )
            await session.commit()

        sys_doc = await service.get_system_settings(admin)
        assert sys_doc.revision == 1
        assert sys_doc.execution.cache_ttl_seconds == 420
        assert sys_doc.execution.fetch_cache_ttl_seconds == 3600
        assert sys_doc.execution.cache_scope is CacheScope.ACCOUNT
        assert sys_doc.cache.backend is CacheBackendKind.SQLITE
        assert sys_doc.cache.vault_revision == 0

        resolved = await service.get_project_settings(admin, project_id)
        assert resolved.schema_version == 4
        assert resolved.effective_settings["execution.cache_ttl_seconds"] == 150
        assert resolved.effective_settings["execution.fetch_cache_ttl_seconds"] == 3600
        assert resolved.effective_settings["execution.cache_scope"] == CacheScope.ACCOUNT.value

        # Writing upgrades persisted schema_version to 4.
        await service.update_system_settings(
            admin,
            SystemSettingsUpdate(
                expected_revision=1,
                routing=sys_doc.routing,
                execution=sys_doc.execution.model_copy(
                    update={"cache_scope": CacheScope.PROJECT_PRIVATE_WRITE}
                ),
                trace=sys_doc.trace,
                safety_limits=sys_doc.safety_limits,
                cache=sys_doc.cache,
            ),
        )
        async with boot.repository.session() as session:
            stored_sys = await SystemSettingsRepository(session).get(SETTINGS_NAMESPACE)
            assert stored_sys is not None
            assert stored_sys.schema_version == SETTINGS_SCHEMA_VERSION == 4
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_update_system_settings_atomic_before_commit_vault_cas_and_rollback(
    tmp_path: Path,
) -> None:
    """before_commit runs inside the same BEGIN IMMEDIATE tx; errors roll back everything."""

    boot = await bootstrap_fresh_alpha(tmp_path / "settings-cas-hook.db")
    try:
        admin = temp_principal(boot.admin_user)
        service = SettingsService(boot.repository)
        member_row = await create_temp_user(boot.repository, temp_email("readonly-member"))
        readonly = temp_principal(member_row)

        hook_calls: list[tuple[int, int | None]] = []

        async def _write_slot(
            session: AsyncSession,
            saved: SystemSettingsDocument,
            prev: SystemSettingsDocument | None,
        ) -> None:
            hook_calls.append(
                (saved.cache.vault_revision, prev.cache.vault_revision if prev else None)
            )
            await session.execute(
                text("INSERT OR REPLACE INTO runtime_settings (key, value_json) VALUES (:k, :v)"),
                {
                    "k": f"cache.qdrant.r{saved.cache.vault_revision}",
                    "v": json.dumps("enc:secret-v1"),
                },
            )

        # 1) Unauthorized actor never invokes before_commit and never mutates settings.
        with pytest.raises(AuthorizationDenied):
            await service.update_system_settings(
                readonly,
                SystemSettingsUpdate(expected_revision=0),
                bump_cache_vault_revision=True,
                before_commit=_write_slot,
            )
        assert hook_calls == []

        # 2) Successful CAS commit bumps vault_revision and persists both settings + hook write.
        saved1 = await service.update_system_settings(
            admin,
            SystemSettingsUpdate(
                expected_revision=0,
                cache=SystemCacheDefaults(
                    backend=CacheBackendKind.QDRANT,
                    qdrant_url="https://qdrant.local:6333/",
                ),
            ),
            bump_cache_vault_revision=True,
            before_commit=_write_slot,
        )
        assert saved1.revision == 1
        assert saved1.cache.vault_revision == 1
        assert hook_calls == [(1, 0)]
        assert await boot.repository.get_runtime_setting("cache.qdrant.r1") == "enc:secret-v1"

        # 3) Non-secret edit preserves vault_revision even if caller attempts to spoof it.
        saved2 = await service.update_system_settings(
            admin,
            SystemSettingsUpdate(
                expected_revision=1,
                cache=saved1.cache.model_copy(
                    update={"vault_revision": 999, "lookup_timeout_ms": 250}
                ),
            ),
            bump_cache_vault_revision=False,
        )
        assert saved2.revision == 2
        assert saved2.cache.vault_revision == 1
        assert saved2.cache.lookup_timeout_ms == 250

        # 4) Stale expected_revision rejects without calling before_commit.
        hook_calls.clear()
        with pytest.raises(SettingsRevisionConflict):
            await service.update_system_settings(
                admin,
                SystemSettingsUpdate(expected_revision=1),
                bump_cache_vault_revision=True,
                before_commit=_write_slot,
            )
        assert hook_calls == []

        # 5) Exception inside before_commit rolls back system_settings, hook DB write, and audit.
        async with boot.repository.session() as session:
            audit_before = len(
                await AuditRepository(session).list_system_events(account_id=boot.account_id)
            )

        async def _write_then_fail(
            session: AsyncSession,
            saved: SystemSettingsDocument,
            _prev: SystemSettingsDocument | None,
        ) -> None:
            await session.execute(
                text("INSERT OR REPLACE INTO runtime_settings (key, value_json) VALUES (:k, :v)"),
                {
                    "k": f"cache.qdrant.r{saved.cache.vault_revision}",
                    "v": json.dumps("should-rollback"),
                },
            )
            raise RuntimeError("simulated vault write failure")

        with pytest.raises(RuntimeError, match="simulated vault write failure"):
            await service.update_system_settings(
                admin,
                SystemSettingsUpdate(
                    expected_revision=2,
                    cache=saved2.cache.model_copy(update={"lookup_timeout_ms": 750}),
                ),
                bump_cache_vault_revision=True,
                before_commit=_write_then_fail,
            )

        still = await service.get_system_settings(admin)
        assert still.revision == 2
        assert still.cache.vault_revision == 1
        assert still.cache.lookup_timeout_ms == 250
        assert await boot.repository.get_runtime_setting("cache.qdrant.r2") is None
        async with boot.repository.session() as session:
            audit_after = len(
                await AuditRepository(session).list_system_events(account_id=boot.account_id)
            )
        assert audit_after == audit_before

        # 6) Corrupt stored system doc can still be replaced (prev=None -> vault_rev=1).
        async with boot.repository.session() as session:
            await SystemSettingsRepository(session).compare_and_set(
                namespace=SETTINGS_NAMESPACE,
                schema_version=99,
                document={},
                expected_revision=2,
            )
            await session.commit()
        repaired = await service.update_system_settings(
            admin,
            SystemSettingsUpdate(expected_revision=3),
            bump_cache_vault_revision=True,
            before_commit=_write_slot,
        )
        assert repaired.revision == 4
        assert repaired.cache.vault_revision == 1
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_project_cache_policy_in_session_thresholds_scope_and_kill_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-session resolution enforces scope ceiling, thresholds, and kill switch."""

    boot = await bootstrap_fresh_alpha(tmp_path / "settings-session-policy.db")
    try:
        admin = temp_principal(boot.admin_user)
        project_id = boot.default_project.id
        service = SettingsService(boot.repository)

        await service.update_system_settings(
            admin,
            SystemSettingsUpdate(
                expected_revision=0,
                execution=SystemExecutionDefaults(
                    cache_scope=CacheScope.PROJECT_PRIVATE_WRITE,
                    cache_similarity_threshold=0.92,
                    cache_fast_accept_threshold=0.96,
                ),
            ),
        )
        # Project widens cache_scope and partially lowers fast_accept below system similarity.
        await service.update_project_settings(
            admin,
            project_id,
            ProjectSettingsUpdate(
                expected_revision=0,
                execution=ExecutionSettings(
                    cache_scope=CacheScope.ACCOUNT,
                    cache_fast_accept_threshold=0.88,
                ),
            ),
        )
        # Multi-step update inverting project's own thresholds fails validation cleanly.
        with pytest.raises(SettingsValidationError, match="cache_fast_accept_threshold"):
            await service.update_project_settings(
                admin,
                project_id,
                ProjectSettingsUpdate(
                    expected_revision=1,
                    execution=ExecutionSettings(cache_similarity_threshold=0.95),
                ),
            )

        context = await ScopedAuthorizationService(boot.repository).resolve_project_context(
            human_principal(admin), project_id
        )
        assert context is not None

        async with boot.repository.session() as session:
            policy = await project_cache_policy_in_session(session, context)
        assert policy.cache_enabled is True
        assert policy.cache_scope is CacheScope.PROJECT_PRIVATE_WRITE
        assert policy.cache_similarity_threshold == 0.92
        assert policy.cache_fast_accept_threshold == 0.92

        monkeypatch.setattr(
            "polyweb.services.settings.get_settings",
            lambda: Settings(cache_enabled=False),
        )
        async with boot.repository.session() as session:
            killed = await project_cache_policy_in_session(session, context)
        assert killed.cache_enabled is False
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_settings_copy_rejects_system_only_cache_fields_and_inverted_merge(
    tmp_path: Path,
) -> None:
    """cache.* fields are SYSTEM_ONLY on copy; inverted threshold merges fail cleanly."""

    boot = await bootstrap_fresh_alpha(tmp_path / "settings-cache-copy.db")
    try:
        admin = temp_principal(boot.admin_user)
        source_id = boot.default_project.id
        target = await ProjectService(boot.repository).create_project(
            admin,
            ProjectCreate(
                name="Copy Target",
                slug="copy-target",
                initial_admin_user_id=admin.id,
            ),
        )
        service = SettingsService(boot.repository)

        await service.update_project_settings(
            admin,
            source_id,
            ProjectSettingsUpdate(
                expected_revision=0,
                execution=ExecutionSettings(
                    cache_scope=CacheScope.PROJECT,
                    cache_fast_accept_threshold=0.88,
                ),
            ),
        )
        await service.update_project_settings(
            admin,
            target.id,
            ProjectSettingsUpdate(
                expected_revision=0,
                execution=ExecutionSettings(cache_similarity_threshold=0.95),
            ),
        )

        # System-only cache.* field is rejected cleanly in copy preview.
        preview = await service.preview_copy(
            admin,
            target.id,
            SettingsCopyRequest(
                source_project_id=source_id,
                expected_source_revision=1,
                expected_target_revision=1,
                expected_system_revision=0,
                mode=SettingsCopyMode.OVERRIDES_ONLY,
                fields=("cache.backend", "execution.cache_scope"),
            ),
        )
        assert [r.field_id for r in preview.rejected] == ["cache.backend"]
        assert preview.rejected[0].reason == COPY_FIELD_SYSTEM_ONLY
        assert [f.field_id for f in preview.fields] == ["execution.cache_scope"]

        # Copying fast_accept=0.88 onto target with similarity=0.95 raises SettingsValidationError.
        with pytest.raises(SettingsValidationError, match="cache_fast_accept_threshold"):
            await service.preview_copy(
                admin,
                target.id,
                SettingsCopyRequest(
                    source_project_id=source_id,
                    expected_source_revision=1,
                    expected_target_revision=1,
                    expected_system_revision=0,
                    mode=SettingsCopyMode.OVERRIDES_ONLY,
                    fields=("execution.cache_fast_accept_threshold",),
                ),
            )
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_partial_threshold_overrides_reconcile_in_get_settings_and_effective_snapshot_copy(
    tmp_path: Path,
) -> None:
    """Both partial-override directions reconcile in get_project_settings and EFFECTIVE_SNAPSHOT."""

    boot = await bootstrap_fresh_alpha(tmp_path / "settings-threshold-reconcile-copy.db")
    try:
        admin = temp_principal(boot.admin_user)
        source_id = boot.default_project.id
        service = SettingsService(boot.repository)
        target_a = await ProjectService(boot.repository).create_project(
            admin,
            ProjectCreate(name="Target A", slug="target-a", initial_admin_user_id=admin.id),
        )
        target_b = await ProjectService(boot.repository).create_project(
            admin,
            ProjectCreate(name="Target B", slug="target-b", initial_admin_user_id=admin.id),
        )

        # Direction A: system (0.92, 0.96) + source override fast_accept=0.88 -> effective 0.92.
        await service.update_system_settings(
            admin,
            SystemSettingsUpdate(
                expected_revision=0,
                execution=SystemExecutionDefaults(
                    cache_similarity_threshold=0.92,
                    cache_fast_accept_threshold=0.96,
                ),
            ),
        )
        await service.update_project_settings(
            admin,
            source_id,
            ProjectSettingsUpdate(
                expected_revision=0,
                execution=ExecutionSettings(cache_fast_accept_threshold=0.88),
            ),
        )
        resolved_a = await service.get_project_settings(admin, source_id)
        assert resolved_a.effective_settings["execution.cache_similarity_threshold"] == 0.92
        assert resolved_a.effective_settings["execution.cache_fast_accept_threshold"] == 0.92
        field_a = resolved_a.fields["execution.cache_fast_accept_threshold"]
        assert field_a.project_override == 0.88
        assert field_a.provenance is SettingsProvenance.SYSTEM_CONSTRAINED
        assert field_a.source_scope is SettingsScope.SYSTEM
        assert field_a.constraint_applied is True

        req_a = SettingsCopyRequest(
            source_project_id=source_id,
            expected_source_revision=1,
            expected_target_revision=0,
            expected_system_revision=1,
            mode=SettingsCopyMode.EFFECTIVE_SNAPSHOT,
        )
        preview_a = await service.preview_copy(admin, target_a.id, req_a)
        assert preview_a.effective_snapshot["execution.cache_fast_accept_threshold"] == 0.92
        applied_a = await service.apply_copy(admin, target_a.id, req_a)
        assert applied_a.target.effective_settings["execution.cache_similarity_threshold"] == 0.92
        assert applied_a.target.effective_settings["execution.cache_fast_accept_threshold"] == 0.92
        authz = ScopedAuthorizationService(boot.repository)
        ctx_a = await authz.resolve_project_context(human_principal(admin), target_a.id)
        assert ctx_a is not None
        async with boot.repository.session() as session:
            pol_a = await project_cache_policy_in_session(session, ctx_a)
        assert (pol_a.cache_similarity_threshold, pol_a.cache_fast_accept_threshold) == (0.92, 0.92)

        # Direction B: system (0.86, 0.90) + source override similarity=0.95 -> effective 0.95.
        await service.update_system_settings(
            admin,
            SystemSettingsUpdate(
                expected_revision=1,
                execution=SystemExecutionDefaults(
                    cache_similarity_threshold=0.86,
                    cache_fast_accept_threshold=0.90,
                ),
            ),
        )
        await service.update_project_settings(
            admin,
            source_id,
            ProjectSettingsUpdate(
                expected_revision=1,
                execution=ExecutionSettings(
                    cache_similarity_threshold=0.95,
                    cache_fast_accept_threshold=None,
                ),
            ),
        )
        resolved_b = await service.get_project_settings(admin, source_id)
        assert resolved_b.effective_settings["execution.cache_similarity_threshold"] == 0.95
        assert resolved_b.effective_settings["execution.cache_fast_accept_threshold"] == 0.95
        field_b = resolved_b.fields["execution.cache_fast_accept_threshold"]
        assert field_b.project_override is None
        assert field_b.provenance is SettingsProvenance.PROJECT_OVERRIDE
        assert field_b.source_scope is SettingsScope.PROJECT
        assert field_b.constraint_applied is False

        req_b = SettingsCopyRequest(
            source_project_id=source_id,
            expected_source_revision=2,
            expected_target_revision=0,
            expected_system_revision=2,
            mode=SettingsCopyMode.EFFECTIVE_SNAPSHOT,
        )
        preview_b = await service.preview_copy(admin, target_b.id, req_b)
        assert preview_b.effective_snapshot["execution.cache_fast_accept_threshold"] == 0.95
        applied_b = await service.apply_copy(admin, target_b.id, req_b)
        assert applied_b.target.effective_settings["execution.cache_similarity_threshold"] == 0.95
        assert applied_b.target.effective_settings["execution.cache_fast_accept_threshold"] == 0.95
        ctx_b = await authz.resolve_project_context(human_principal(admin), target_b.id)
        assert ctx_b is not None
        async with boot.repository.session() as session:
            pol_b = await project_cache_policy_in_session(session, ctx_b)
        assert (pol_b.cache_similarity_threshold, pol_b.cache_fast_accept_threshold) == (0.95, 0.95)
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_corrupt_system_settings_repair_preserves_monotonic_vault_revision(
    tmp_path: Path,
) -> None:
    """Repairing a partially corrupt system_settings row never resets valid vault_revision."""

    boot = await bootstrap_fresh_alpha(tmp_path / "settings-corrupt-vault-rev.db")
    try:
        admin = temp_principal(boot.admin_user)
        service = SettingsService(boot.repository)

        # Seed corrupt unrelated field (routing.max_attempts=999) with valid vault_revision=2.
        async with boot.repository.session() as session:
            assert await SystemSettingsRepository(session).compare_and_set(
                namespace=SETTINGS_NAMESPACE,
                schema_version=SETTINGS_SCHEMA_VERSION,
                document={"routing": {"max_attempts": 999}, "cache": {"vault_revision": 2}},
                expected_revision=0,
            )
            await session.commit()

        # Repair without bump preserves vault_revision=2 (never resets to 0).
        repaired_keep = await service.update_system_settings(
            admin,
            SystemSettingsUpdate(expected_revision=1),
            bump_cache_vault_revision=False,
        )
        assert repaired_keep.revision == 2
        assert repaired_keep.cache.vault_revision == 2

        # Re-seed corrupt row at rev=2 with vault_revision=2; repair with bump -> 3 (never 1).
        async with boot.repository.session() as session:
            assert await SystemSettingsRepository(session).compare_and_set(
                namespace=SETTINGS_NAMESPACE,
                schema_version=SETTINGS_SCHEMA_VERSION,
                document={"routing": {"max_attempts": 999}, "cache": {"vault_revision": 2}},
                expected_revision=2,
            )
            await session.commit()

        async def _repair_vault_hook(
            _s: AsyncSession, _saved: SystemSettingsDocument, _prev: SystemSettingsDocument | None
        ) -> None:
            return None

        repaired_bump = await service.update_system_settings(
            admin,
            SystemSettingsUpdate(expected_revision=3),
            bump_cache_vault_revision=True,
            before_commit=_repair_vault_hook,
        )
        assert repaired_bump.revision == 4
        assert repaired_bump.cache.vault_revision == 3

        # Corrupt non-int/bool/negative vault_revision gracefully falls back to 0.
        rev = 4
        for bad_cache in (
            {"vault_revision": True},
            {"vault_revision": False},
            {"vault_revision": -3},
            {"vault_revision": "2"},
            {"vault_revision": 2.5},
            "not-a-dict",
        ):
            async with boot.repository.session() as session:
                assert await SystemSettingsRepository(session).compare_and_set(
                    namespace=SETTINGS_NAMESPACE,
                    schema_version=SETTINGS_SCHEMA_VERSION,
                    document={"routing": {"max_attempts": 999}, "cache": bad_cache},
                    expected_revision=rev,
                )
                await session.commit()
            rev += 1
            fallback = await service.update_system_settings(
                admin,
                SystemSettingsUpdate(expected_revision=rev),
                bump_cache_vault_revision=False,
            )
            rev += 1
            assert fallback.revision == rev
            assert fallback.cache.vault_revision == 0
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_secret_only_vault_bump_audit_and_resolution_cache_rollback_consistency(
    tmp_path: Path,
) -> None:
    """Zero-diff vault bump audits cache.vault_revision; failed hook keeps cache unpoisoned."""

    boot = await bootstrap_fresh_alpha(tmp_path / "settings-audit-and-cache.db")
    try:
        admin = temp_principal(boot.admin_user)
        project_id = boot.default_project.id
        service = SettingsService(boot.repository)

        initial = await service.update_system_settings(
            admin,
            SystemSettingsUpdate(
                expected_revision=0,
                cache=SystemCacheDefaults(lookup_timeout_ms=250),
            ),
            bump_cache_vault_revision=False,
        )
        assert initial.revision == 1
        assert initial.cache.vault_revision == 0

        # Non-bump edit must not report cache.vault_revision in audit detail.
        async with boot.repository.session() as session:
            events_initial = await AuditRepository(session).list_system_events(
                account_id=boot.account_id
            )
        assert "cache.vault_revision" not in events_initial[0].detail["fields"]

        # Secret-only rotation with zero payload diff bumps revision, vault_revision, runs hook,
        # and records cache.vault_revision in audit detail["fields"].
        hook_ran: list[int] = []

        async def _record_hook(
            _session: AsyncSession,
            saved: SystemSettingsDocument,
            _prev: SystemSettingsDocument | None,
        ) -> None:
            hook_ran.append(saved.cache.vault_revision)

        rotated = await service.update_system_settings(
            admin,
            SystemSettingsUpdate(
                expected_revision=1,
                routing=initial.routing,
                execution=initial.execution,
                trace=initial.trace,
                safety_limits=initial.safety_limits,
                cache=initial.cache,
            ),
            bump_cache_vault_revision=True,
            before_commit=_record_hook,
        )
        assert rotated.revision == 2
        assert rotated.cache.vault_revision == 1
        assert hook_ran == [1]
        async with boot.repository.session() as session:
            events_rotated = await AuditRepository(session).list_system_events(
                account_id=boot.account_id
            )
        assert events_rotated[0].detail == {
            "revision": 2,
            "fields": ["cache.vault_revision"],
        }

        # Populate _RESOLUTION_CACHE before a failing before_commit rollback.
        before_res = await service.get_project_settings(admin, project_id)
        assert before_res.system_revision == 2
        assert before_res.effective_settings["cache.lookup_timeout_ms"] == 250

        async def _abort(
            _session: AsyncSession,
            _saved: SystemSettingsDocument,
            _prev: SystemSettingsDocument | None,
        ) -> None:
            raise RuntimeError("abort before commit")

        with pytest.raises(RuntimeError, match="abort before commit"):
            await service.update_system_settings(
                admin,
                SystemSettingsUpdate(
                    expected_revision=2,
                    cache=rotated.cache.model_copy(update={"lookup_timeout_ms": 900}),
                ),
                bump_cache_vault_revision=True,
                before_commit=_abort,
            )

        # Cached read and uncached DB read both match pre-rollback state.
        after_cached = await service.get_project_settings(admin, project_id)
        assert after_cached.system_revision == 2
        assert after_cached.effective_settings["cache.lookup_timeout_ms"] == 250
        _RESOLUTION_CACHE.clear()
        after_fresh = await service.get_project_settings(admin, project_id)
        assert after_fresh == after_cached
    finally:
        await boot.repository.close()


@pytest.mark.asyncio
async def test_foundation_vault_cas_invariants_multi_ns_tx_and_pre_encryption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify structural Vault CAS guards, dual-namespace CAS rollback, and pre-encryption."""

    import os

    from pydantic import SecretStr, ValidationError

    from polyweb.infrastructure.cryptography import MasterKey, SecretCodec
    from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, SecretSlotConflict
    from polyweb.models.cache_admin import CacheSystemConfigUpdate
    from polyweb.services import cache_admin as ca
    from polyweb.services import secret_slots as sl

    boot = await bootstrap_fresh_alpha(tmp_path / "foundation-vault-cas.db")
    try:
        admin = temp_principal(boot.admin_user)
        outsider = temp_principal(
            await create_temp_user(boot.repository, temp_email("foundation-outsider"))
        )
        project_id = boot.default_project.id
        service = SettingsService(boot.repository)
        codec = SecretCodec(MasterKey(os.urandom(32)))
        store = EncryptedDbSecretStore(boot.repository, codec)

        # 1) B1 invariant + StrictInt wire guard on expected_revision.
        with pytest.raises(ValidationError):
            SystemSettingsUpdate(expected_revision=True)
        with pytest.raises(SettingsValidationError, match="before_commit"):
            await service.update_system_settings(
                admin,
                SystemSettingsUpdate(expected_revision=0),
                bump_cache_vault_revision=True,
            )

        # Spy on codec.encrypt inside vs outside BEGIN IMMEDIATE.
        in_tx = False
        enc_inside_tx: list[str] = []
        enc_outside_tx: list[str] = []
        orig_encrypt = codec.encrypt
        orig_run_serialized = sl.SecretSlotService.apply_plan_in_session

        def _spy_encrypt(plaintext: str, *, context: str) -> str:
            (enc_inside_tx if in_tx else enc_outside_tx).append(context)
            return orig_encrypt(plaintext, context=context)

        async def _spy_apply(
            self_sl: sl.SecretSlotService,
            session: AsyncSession,
            plan: sl.SlotPlan,
            *,
            prev_rev: int,
            next_rev: int,
            slots: tuple[str, ...],
            slot_fn: sl.SlotNameFn,
            prepared: sl.PreparedVaultPlan | None = None,
        ) -> None:
            nonlocal in_tx
            in_tx = True
            try:
                await orig_run_serialized(
                    self_sl,
                    session,
                    plan,
                    prev_rev=prev_rev,
                    next_rev=next_rev,
                    slots=slots,
                    slot_fn=slot_fn,
                    prepared=prepared,
                )
            finally:
                in_tx = False

        monkeypatch.setattr(codec, "encrypt", _spy_encrypt)
        monkeypatch.setattr(sl.SecretSlotService, "apply_plan_in_session", _spy_apply)

        # 2) Pre-encryption: update_system_cache_config encrypts BOTH new + copy-forward outside tx.
        cfg_a = SystemCacheDefaults(
            backend=CacheBackendKind.QDRANT,
            qdrant_url="https://qdrant-a.example:6333",
            embedding_base_url="https://embed-a.example/v1",
        )
        r0 = await ca.update_system_cache_config(
            boot.repository,
            store,
            admin,
            CacheSystemConfigUpdate(
                expected_revision=0,
                config=cfg_a,
                qdrant_api_key=SecretStr("sk-qdrant-v0"),
                embedding_api_key=SecretStr("sk-embed-v0"),
            ),
        )
        assert r0.revision == 1 and r0.config.vault_revision == 1
        assert enc_inside_tx == []
        enc_outside_tx.clear()

        resp = await ca.update_system_cache_config(
            boot.repository,
            store,
            admin,
            CacheSystemConfigUpdate(
                expected_revision=1,
                config=cfg_a,
                qdrant_api_key=SecretStr("sk-qdrant-v1"),
            ),
        )
        assert resp.revision == 2 and resp.config.vault_revision == 2
        assert enc_inside_tx == []
        assert set(enc_outside_tx) == {"cache.qdrant.r2", "cache.embedding.r2"}
        assert await store.get("cache.qdrant.r2") == "sk-qdrant-v1"
        assert await store.get("cache.embedding.r2") == "sk-embed-v0"

        # 3) B2 invariant: unbumped write cannot repoint an endpoint that has an active vault slot.
        with pytest.raises(SettingsValidationError, match="active vault secret"):
            await service.update_system_settings(
                admin,
                SystemSettingsUpdate(
                    expected_revision=2,
                    cache=resp.config.model_copy(
                        update={"qdrant_url": "https://qdrant-b.example:6333"}
                    ),
                ),
            )

        # 4) Multi-namespace atomic commit (storage + cache) + dual-revision CAS conflict check.
        cached_before = await service.get_project_settings(admin, project_id)
        assert cached_before.system_revision == 2

        def storage_slot_fn(slot: str, rev: int) -> str:
            return sl.format_vault_slot_name("storage", slot, rev)

        storage_plan = {"sql_password": ("pg-secret-1", False)}
        storage_prep = await sl.SecretSlotService(store).prepare_plan(
            storage_plan, prev_rev=0, next_rev=1, slots=("sql_password",), slot_fn=storage_slot_fn
        )

        async def _dual_commit(session: AsyncSession) -> tuple[int, int]:
            cur_sys = await service.read_system_settings_in_session(
                session, admin, permission=PermissionAction.SYSTEM_SETTINGS_WRITE
            )
            st_row = await service.cas_namespace_in_session(
                session,
                namespace="storage",
                schema_version=1,
                document={"vault_revision": 1},
                expected_revision=0,
            )
            await sl.SecretSlotService(store).apply_plan_in_session(
                session,
                storage_plan,
                prev_rev=0,
                next_rev=1,
                slots=("sql_password",),
                slot_fn=storage_slot_fn,
                prepared=storage_prep,
            )
            saved_sys = await service.apply_system_settings_in_session(
                session,
                admin,
                SystemSettingsUpdate(
                    expected_revision=cur_sys.revision,
                    cache=cur_sys.cache.model_copy(update={"lookup_timeout_ms": 333}),
                ),
                extra_audit_fields=("storage.vector",),
            )
            return st_row.revision, saved_sys.revision

        enc_inside_tx.clear()
        st_rev, sys_rev = await service.run_system_transaction(
            admin, _dual_commit, expected_revisions={"storage": 0, SETTINGS_NAMESPACE: 2}
        )
        assert (st_rev, sys_rev) == (1, 3)
        assert enc_inside_tx == []
        assert await store.get("storage.sql_password.r1") == "pg-secret-1"
        assert (await service.get_project_settings(admin, project_id)).system_revision == 3

        # Concurrent cache-only edit bumps SETTINGS_NAMESPACE to 4; stale dual-rev tx gets 409.
        await service.update_system_settings(
            admin,
            SystemSettingsUpdate(
                expected_revision=3,
                cache=(await service.get_system_settings(admin)).cache.model_copy(
                    update={"lookup_timeout_ms": 444}
                ),
            ),
        )
        with pytest.raises(SettingsRevisionConflict):
            await service.run_system_transaction(
                admin,
                _dual_commit,
                expected_revisions={"storage": 1, SETTINGS_NAMESPACE: 3},
            )

        # Rollback on SecretSlotConflict inside multi-namespace tx leaves both namespaces intact.
        async def _conflict_tx(session: AsyncSession) -> None:
            await service.cas_namespace_in_session(
                session,
                namespace="storage",
                schema_version=1,
                document={"vault_revision": 2},
                expected_revision=1,
            )
            raise SecretSlotConflict("storage.sql_password.r2")

        with pytest.raises(SettingsConflict):
            await service.run_system_transaction(
                admin, _conflict_tx, expected_revisions={"storage": 1, SETTINGS_NAMESPACE: 4}
            )
        async with boot.repository.session() as session:
            assert (await SystemSettingsRepository(session).revision("storage")) == 1
            with pytest.raises(AuthorizationDenied):
                await service.read_system_settings_in_session(session, outsider)
            with pytest.raises(SettingsNotFound):
                await service.read_project_settings_document_in_session(
                    session, outsider, project_id
                )
            pdoc, prev_r, sdoc = await service.read_project_settings_document_in_session(
                session, admin, project_id
            )
            assert (prev_r, pdoc.revision, sdoc.revision) == (0, 1, 4)

        # Project multi-namespace expected_revisions conflict check.
        async def _noop_proj_tx(
            _s: AsyncSession, doc: ProjectSettingsDocument, _req: object
        ) -> tuple[ProjectSettingsDocument, list[str]]:
            await asyncio.sleep(0)
            return doc, []

        with pytest.raises(SettingsRevisionConflict):
            await service.mutate_project_settings_document(
                admin,
                project_id,
                expected_revision=0,
                expected_revisions={"models": 1},
                transform=_noop_proj_tx,
            )

        # 5) Raw cas_namespace_in_session reserves SETTINGS_NAMESPACE and rejects blank names.
        for bad_ns in (SETTINGS_NAMESPACE, "", " storage "):

            async def _bad_cas(session: AsyncSession, _ns: str = bad_ns) -> None:
                await service.cas_namespace_in_session(
                    session, namespace=_ns, schema_version=1, document={}, expected_revision=0
                )

            with pytest.raises(SettingsValidationError):
                await service.run_system_transaction(admin, _bad_cas)

        # 6) IDNA 2008 origin separation + corrupt-repair active-secret origin guard.
        idn_cfg = SystemCacheDefaults(
            backend=CacheBackendKind.QDRANT,
            qdrant_url="https://strasse.example:6333",
        )
        r_idn = await ca.update_system_cache_config(
            boot.repository,
            store,
            admin,
            CacheSystemConfigUpdate(
                expected_revision=4,
                config=idn_cfg,
                qdrant_api_key=SecretStr("sk-idn-secret"),
            ),
        )
        assert r_idn.revision == 5 and r_idn.config.vault_revision == 3
        with pytest.raises(SettingsValidationError, match="active vault secret"):
            await service.update_system_settings(
                admin,
                SystemSettingsUpdate(
                    expected_revision=5,
                    cache=r_idn.config.model_copy(
                        update={"qdrant_url": "https://straße.example:6333"}
                    ),
                ),
            )
        # Corrupt stored row with unrelated invalid routing while cache.qdrant.r3 is active:
        async with boot.repository.session() as session:
            assert await SystemSettingsRepository(session).compare_and_set(
                namespace=SETTINGS_NAMESPACE,
                schema_version=SETTINGS_SCHEMA_VERSION,
                document={
                    "routing": {"max_attempts": 999},
                    "cache": {"qdrant_url": "https://strasse.example:6333", "vault_revision": 3},
                },
                expected_revision=5,
            )
            await session.commit()
        with pytest.raises(SettingsValidationError, match="active vault secret"):
            await service.update_system_settings(
                admin,
                SystemSettingsUpdate(
                    expected_revision=6,
                    cache=idn_cfg.model_copy(update={"qdrant_url": "https://evil.example:6333"}),
                ),
            )
        repaired_same = await service.update_system_settings(
            admin,
            SystemSettingsUpdate(expected_revision=6, cache=idn_cfg),
        )
        assert repaired_same.revision == 7 and repaired_same.cache.vault_revision == 3
        # Corrupt non-dict cache fails closed when cache.qdrant.r0 is active.
        await store.set("cache.qdrant.r0", "sk-r0-active")
        async with boot.repository.session() as session:
            assert await SystemSettingsRepository(session).compare_and_set(
                namespace=SETTINGS_NAMESPACE,
                schema_version=SETTINGS_SCHEMA_VERSION,
                document={"routing": {"max_attempts": 999}, "cache": "not-a-dict"},
                expected_revision=7,
            )
            await session.commit()
        with pytest.raises(SettingsValidationError, match="active vault secret"):
            await service.update_system_settings(
                admin,
                SystemSettingsUpdate(expected_revision=8, cache=idn_cfg),
            )
        # B1-R2: corrupt or Pydantic-coerced vault_revision (including missing in v4) with
        # matching URL fails closed when target r0 slot is active.
        rev_cursor = 8
        for bad_cache_doc in (
            {"qdrant_url": "https://strasse.example:6333", "vault_revision": "bad"},
            {"qdrant_url": "https://strasse.example:6333", "vault_revision": False},
            {"qdrant_url": "https://strasse.example:6333", "vault_revision": "0"},
            {"qdrant_url": "https://strasse.example:6333", "vault_revision": None},
            {"qdrant_url": "https://strasse.example:6333"},
        ):
            async with boot.repository.session() as session:
                assert await SystemSettingsRepository(session).compare_and_set(
                    namespace=SETTINGS_NAMESPACE,
                    schema_version=SETTINGS_SCHEMA_VERSION,
                    document={"cache": bad_cache_doc},
                    expected_revision=rev_cursor,
                )
                await session.commit()
            rev_cursor += 1
            with pytest.raises(SettingsValidationError, match="active vault secret"):
                await service.update_system_settings(
                    admin,
                    SystemSettingsUpdate(expected_revision=rev_cursor, cache=idn_cfg),
                )
        # Control-only raw classifier_base_url fails closed when cache.classifier.r3 is active,
        # whereas legacy v3 row without cache.vault_revision stays trusted at r0.
        await store.set("cache.classifier.r3", "sk-clf-r3")
        async with boot.repository.session() as session:
            assert await SystemSettingsRepository(session).compare_and_set(
                namespace=SETTINGS_NAMESPACE,
                schema_version=SETTINGS_SCHEMA_VERSION,
                document={
                    "routing": {"max_attempts": 999},
                    "cache": {"classifier_base_url": "\n\t", "vault_revision": 3},
                },
                expected_revision=rev_cursor,
            )
            await session.commit()
        rev_cursor += 1
        with pytest.raises(SettingsValidationError, match="active vault secret"):
            await service.update_system_settings(
                admin,
                SystemSettingsUpdate(expected_revision=rev_cursor, cache=SystemCacheDefaults()),
            )
        async with boot.repository.session() as session:
            assert await SystemSettingsRepository(session).compare_and_set(
                namespace=SETTINGS_NAMESPACE,
                schema_version=3,
                document={"routing": {"max_attempts": 4}},
                expected_revision=rev_cursor,
            )
            await session.commit()
        rev_cursor += 1
        legacy_ok = await service.update_system_settings(
            admin,
            SystemSettingsUpdate(expected_revision=rev_cursor, cache=SystemCacheDefaults()),
        )
        assert legacy_ok.revision == rev_cursor + 1 and legacy_ok.cache.vault_revision == 0
    finally:
        await boot.repository.close()
