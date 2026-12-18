"""Integration tests for ModelRegistryService real-SQLite BEGIN IMMEDIATE atomicity."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from polyweb.infrastructure.cryptography import MasterKey, SecretCodec
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca_models
from polyweb.models import model_registry as mr
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.models.users import UserPrincipal
from polyweb.services import cache_admin as ca
from polyweb.services import model_registry as svc
from polyweb.services import settings as ss
from tests.fixtures.alpha_fixtures import bootstrap_fresh_alpha


def _bind(**kw: Any) -> mr.CapabilityBindingUpdate:
    return mr.CapabilityBindingUpdate.model_validate(kw)


@pytest.mark.asyncio
async def test_real_sqlite_begin_immediate_atomicity_and_rollback(tmp_path: Path) -> None:
    boot = await bootstrap_fresh_alpha(tmp_path / "models-registry.db")
    try:
        admin = UserPrincipal(
            id=boot.admin_user.id,
            email=boot.admin_user.email,
            session_id=boot.admin_principal.session_id,
            is_active=True,
            is_verified=True,
        )
        store = EncryptedDbSecretStore(boot.repository, SecretCodec(MasterKey(os.urandom(32))))
        await store.set("cache.qdrant.r0", "qdrant-real-secret")
        reg = svc.ModelRegistryService(boot.repository, store)
        s1 = await reg.update_system_models(
            admin,
            mr.SystemModelsConfigUpdate(
                expected_revision=0,
                embedding=_bind(
                    enabled=True,
                    provider_preset="openai",
                    backend="openai_compat",
                    base_url="https://api.openai.com/v1",
                    model="text-embedding-3-small",
                    api_key="sk-real-emb-1234567890",
                ),
                llm=_bind(
                    enabled=True,
                    provider_preset="openrouter",
                    backend="openai_compat",
                    base_url="https://openrouter.ai/api/v1",
                    model="openai/gpt-4o-mini",
                    api_key="sk-real-llm-9876543210",
                ),
            ),
        )
        assert s1.revision == 1
        assert s1.vault_revision == 1
        assert s1.embedding.api_key_configured is True
        assert s1.embedding.api_key_hint == "****7890"
        assert s1.llm is not None
        assert s1.llm.api_key_configured is True
        assert await store.get("cache.qdrant.r1") == "qdrant-real-secret"
        assert await store.get("cache.embedding.r1") == "sk-real-emb-1234567890"
        assert await store.get("models.system.llm.r1") == "sk-real-llm-9876543210"
        # Pre-occupy cache.rerank.r2 so the next BEGIN IMMEDIATE write hits SecretSlotConflict
        # and rolls back SETTINGS_NAMESPACE, MODELS_NAMESPACE, and all vault slots atomically.
        await store.set("cache.rerank.r2", "preoccupied-conflict-slot")
        with pytest.raises(ss.SettingsConflict):
            await reg.update_system_models(
                admin,
                mr.SystemModelsConfigUpdate(
                    expected_revision=s1.revision,
                    embedding=_bind(
                        enabled=True,
                        provider_preset="openai",
                        backend="openai_compat",
                        base_url="https://api.openai.com/v1",
                        model="text-embedding-3-large",
                    ),
                    rerank=_bind(
                        enabled=True,
                        provider_preset="cohere",
                        backend="cohere_v2",
                        base_url="https://api.cohere.com",
                        api_key="co-should-rollback-1234",
                    ),
                ),
            )
        after = await reg.get_system_models(admin)
        assert after.revision == 1
        assert after.vault_revision == 1
        assert after.embedding.model == "text-embedding-3-small"
        assert after.rerank.enabled is False
        assert await store.get("cache.qdrant.r2") is None
        assert await store.get("cache.embedding.r2") is None
        assert await store.get("cache.embedding.r1") == "sk-real-emb-1234567890"

        # Verify real project-scoped update + single-snapshot read on the default project.
        pid = boot.default_project.id
        p1 = await reg.update_project_models(
            admin,
            pid,
            mr.ProjectModelsOverrideUpdate(
                expected_revision=0,
                rerank=_bind(
                    enabled=True,
                    provider_preset="cohere",
                    backend="cohere_v2",
                    base_url="https://api.cohere.com",
                    api_key="co-proj-real-56789012",
                ),
            ),
        )
        assert p1.revision == 1
        assert p1.vault_revision == 1
        assert p1.rerank is not None
        assert p1.rerank.api_key_configured is True
        assert p1.rerank.api_key_hint == "****9012"
        fetched = await reg.get_project_models(admin, pid)
        assert fetched.revision == 1
        assert fetched.rerank is not None
        assert fetched.rerank.api_key_configured is True

        # Project BEGIN IMMEDIATE rollback on SecretSlotConflict leaves settings & vault intact.
        await store.set(f"models.project.{pid}.embedding.r1", "preoccupied-proj-slot")
        with pytest.raises(ss.SettingsConflict):
            await reg.update_project_models(
                admin,
                pid,
                mr.ProjectModelsOverrideUpdate(
                    expected_revision=1,
                    embedding=_bind(
                        enabled=True,
                        provider_preset="openai",
                        backend="openai_compat",
                        base_url="https://api.openai.com/v1",
                        model="text-embedding-3-large",
                        api_key="sk-proj-should-rollback",
                    ),
                ),
            )
        after_proj = await reg.get_project_models(admin, pid)
        assert after_proj.revision == 1
        assert after_proj.embedding is None

        # Legacy cache_models_vault_revision bump via classifier + unrelated ModelRegistry llm
        # edit must preserve cache_models_rerank_vault_origin and runtime slot.
        await ca.update_project_cache_models(
            boot.repository,
            store,
            admin,
            pid,
            ca_models.ProjectCacheModelsUpdate(
                expected_revision=1,
                config=pm.ProjectCacheModelOverrides(
                    rerank_backend=cm.RerankBackendKind.COHERE_V2,
                    rerank_base_url="https://api.cohere.com",
                    classifier_backend=cm.ClassifierBackendKind.SYSTEMONE_HTTP,
                    classifier_base_url="https://openrouter.ai",
                    classifier_model="google/gemini-decision-2",
                ),
                classifier_api_key=SecretStr("or-cls-secret-9999"),
            ),
        )
        p3 = await reg.update_project_models(
            admin,
            pid,
            mr.ProjectModelsOverrideUpdate(
                expected_revision=2,
                llm=_bind(
                    enabled=True,
                    provider_preset="openai",
                    backend="openai_compat",
                    base_url="https://api.openai.com/v1",
                    model="gpt-4o-mini",
                ),
            ),
        )
        assert p3.revision == 3 and p3.vault_revision == 2
        assert p3.rerank is not None and p3.rerank.api_key_configured is True
        pdoc, _, sdoc = await ss.SettingsService(boot.repository).get_project_settings_document(
            admin, pid
        )
        assert pdoc.cache_models_rerank_vault_origin == "https://api.cohere.com:443"
        resolved = sm.resolve_cache_policy(system=sdoc, project=pdoc, project_id=pid)
        assert resolved.rerank_vault_slot == f"cache.project.{pid}.rerank.r2"
    finally:
        await boot.repository.close()
