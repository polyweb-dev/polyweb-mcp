"""Unit tests for the shared Model & Intelligence Registry service."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any, cast
from urllib.parse import quote
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters import cache_embedding as ce
from polyweb.adapters import cache_reranker as cr
from polyweb.infrastructure.encrypted_store import SecretSlotConflict
from polyweb.models import cache as cm
from polyweb.models import model_registry as mr
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.models.users import UserPrincipal
from polyweb.persistence import cache as pc
from polyweb.persistence import fast_reads
from polyweb.persistence import settings as ps
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_semantic as sem
from polyweb.services import cache_semantic_core as sem_core
from polyweb.services import execution_scope as exec_scope
from polyweb.services import model_registry as svc
from polyweb.services import settings as ss
from polyweb.services.authorization import AuthorizationDenied

type _Doc = sm.SystemSettingsDocument
type _Tx = tuple[dict[str, str], set[str]]

_UID = uuid4()
_PID = uuid4()
_ADMIN = UserPrincipal(id=_UID, email="a@x.io", session_id=_UID, is_active=True, is_verified=True)
_NO_PRIV = _ADMIN.model_copy(update={"id": uuid4(), "email": "np@x.io"})
_DENIED_PRIV = AuthorizationDenied(
    pm.AuthorizationDecision(
        allowed=False,
        required_permission=pm.PermissionAction.CREDENTIALS_MANAGE_PRIVATE,
        scope_type=pm.ScopeType.PROJECT,
    )
)


class _SessionVault:
    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self.slots, self.tombstones, self.writes, self.reads = dict(initial or {}), set[str](), 0, 0
        self.fail_slot: str | None = None

    async def get(self, name: str) -> str | None:
        self.reads += 1
        return None if name in self.tombstones else self.slots.get(name)

    async def set(self, name: str, value: str) -> None:
        self.writes, self.slots[name] = self.writes + 1, value

    async def delete(self, name: str) -> None:
        self.writes += 1

    async def get_in_session(self, s: AsyncSession, name: str) -> str | None:
        self.reads += 1
        w, t = cast(_Tx, s)
        return None if name in t or name in self.tombstones else w.get(name, self.slots.get(name))

    async def create_slot_in_session(self, s: AsyncSession, name: str, val: str) -> None:
        if self.fail_slot == name:
            raise SecretSlotConflict(name)
        cast(_Tx, s)[0][name] = val

    async def tombstone_in_session(self, s: AsyncSession, name: str) -> None:
        w, t = cast(_Tx, s)
        w.pop(name, None)
        t.add(name)

    def commit(self, tx: _Tx) -> None:
        w, t = tx
        self.writes += len(w) + len(t)
        self.tombstones.update(t)
        self.slots = {k: v for k, v in self.slots.items() if k not in t} | w


class _Harness:
    def __init__(
        self,
        sdoc: _Doc | None = None,
        pdoc: pm.ProjectSettingsDocument | None = None,
        vault: _SessionVault | None = None,
        *,
        no_store: bool = False,
    ) -> None:
        self.sdoc = sdoc or sm.SystemSettingsDocument(revision=0)
        self.pdoc = pdoc or pm.ProjectSettingsDocument()
        self.prev = 0
        self.vault: _SessionVault | None = None if no_store else (vault or _SessionVault())
        self.sys_ns: dict[str, ps.StoredSettings] = {}
        self.prj_ns: dict[tuple[UUID, str], ps.StoredSettings] = {}
        self.repo = cast(SQLiteRepository, self)
        self.priv_allowed = True
        self.session_opens = 0
        self.retry_hook: Callable[[], None] | None = None

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        self.session_opens += 1
        yield cast(AsyncSession, ({}, set()))

    async def read_system_settings_in_session(
        self,
        _s: AsyncSession,
        _actor: UserPrincipal,
        *,
        permission: pm.PermissionAction = pm.PermissionAction.SYSTEM_SETTINGS_READ,
    ) -> _Doc:
        _ = permission
        return self.sdoc

    async def cas_namespace_in_session(
        self,
        _s: AsyncSession,
        *,
        namespace: str,
        schema_version: int,
        document: dict[str, Any],
        expected_revision: int,
        project_id: UUID | None = None,
    ) -> ps.StoredSettings:
        if project_id is None:
            cur = self.sys_ns.get(namespace)
            if (0 if cur is None else cur.revision) != expected_revision:
                raise ss.SettingsRevisionConflict()
            row = ps.StoredSettings(
                namespace, schema_version, dict(document), expected_revision + 1
            )
            self.sys_ns[namespace] = row
            return row
        cur = self.prj_ns.get((project_id, namespace))
        if (0 if cur is None else cur.revision) != expected_revision:
            raise ss.SettingsRevisionConflict()
        row = ps.StoredSettings(namespace, schema_version, dict(document), expected_revision + 1)
        self.prj_ns[(project_id, namespace)] = row
        return row

    async def apply_system_settings_in_session(
        self,
        session: AsyncSession,
        _actor: UserPrincipal,
        update: sm.SystemSettingsUpdate,
        *,
        bump_cache_vault_revision: bool = False,
        before_commit: Callable[[AsyncSession, _Doc, _Doc | None], Awaitable[None]] | None = None,
        expected_revisions: dict[str, int] | None = None,
        extra_audit_fields: Sequence[str] = (),
    ) -> _Doc:
        _ = expected_revisions, extra_audit_fields
        if bump_cache_vault_revision and before_commit is None:
            raise ss.SettingsValidationError("bump requires before_commit")
        if update.expected_revision != self.sdoc.revision:
            raise ss.SettingsRevisionConflict()
        prev = self.sdoc
        next_vrev = prev.cache.vault_revision + int(bump_cache_vault_revision)
        cache_doc = update.cache.model_copy(update={"vault_revision": next_vrev})
        doc = sm.SystemSettingsDocument(
            routing=update.routing,
            execution=update.execution,
            trace=update.trace,
            safety_limits=update.safety_limits,
            cache=cache_doc,
            revision=prev.revision + 1,
        )
        if before_commit is not None:
            await before_commit(session, doc, prev)
        self.sdoc = doc
        return doc

    async def run_system_transaction(
        self,
        _actor: UserPrincipal,
        operation: Callable[[AsyncSession], Awaitable[Any]],
        *,
        expected_revisions: dict[str, int] | None = None,
        extra_permissions: Sequence[pm.PermissionAction] = (),
        invalidate_resolution_cache: bool = True,
    ) -> Any:
        _ = expected_revisions, extra_permissions, invalidate_resolution_cache
        if self.retry_hook is not None:
            hook, self.retry_hook = self.retry_hook, None
            snap_sdoc, snap_ns = self.sdoc, dict(self.sys_ns)
            await operation(cast(AsyncSession, ({}, set())))
            self.sdoc, self.sys_ns = snap_sdoc, snap_ns
            hook()
        tx: _Tx = ({}, set())
        snap_sdoc, snap_ns = self.sdoc, dict(self.sys_ns)
        try:
            res = await operation(cast(AsyncSession, tx))
        except Exception:
            self.sdoc, self.sys_ns = snap_sdoc, snap_ns
            raise
        if self.vault is not None:
            self.vault.commit(tx)
        return res

    async def read_project_settings_document_in_session(
        self,
        _s: AsyncSession,
        _actor: UserPrincipal,
        _pid: UUID,
        *,
        permissions: Sequence[pm.PermissionAction] = (pm.PermissionAction.SETTINGS_READ,),
    ) -> tuple[pm.ProjectSettingsDocument, int, _Doc]:
        _ = permissions
        return self.pdoc, self.prev, self.sdoc

    async def mutate_project_settings_document(
        self,
        actor: UserPrincipal,
        pid: UUID,
        *,
        expected_revision: int,
        extra_permissions: Sequence[pm.PermissionAction] = (),
        transform: Callable[..., Awaitable[tuple[pm.ProjectSettingsDocument, list[str]]]],
    ) -> tuple[pm.ProjectSettingsDocument, int, _Doc]:
        if expected_revision != self.prev:
            raise ss.SettingsRevisionConflict()

        async def _req(perms: Sequence[pm.PermissionAction]) -> None:
            if pm.PermissionAction.CREDENTIALS_MANAGE_PRIVATE in perms and (
                actor.id != _ADMIN.id or not self.priv_allowed
            ):
                raise _DENIED_PRIV

        await _req(extra_permissions)
        if self.retry_hook is not None:
            hook, self.retry_hook = self.retry_hook, None
            snap_ns = dict(self.prj_ns)
            await transform(cast(AsyncSession, ({}, set())), self.pdoc, _req)
            self.prj_ns = snap_ns
            hook()
        tx: _Tx = ({}, set())
        nxt, _ = await transform(cast(AsyncSession, tx), self.pdoc, _req)
        if self.vault is not None:
            self.vault.commit(tx)
        self.pdoc, self.prev = nxt, self.prev + 1
        return self.pdoc, self.prev, self.sdoc

    def install(self, mp: pytest.MonkeyPatch) -> svc.ModelRegistryService:
        h = self

        class _SysRepo:
            def __init__(self, _s: AsyncSession) -> None:
                pass

            async def get(self, ns: str) -> ps.StoredSettings | None:
                if ns == sm.SETTINGS_NAMESPACE:
                    if h.sdoc.revision == 0 and h.sdoc == sm.SystemSettingsDocument(revision=0):
                        return None
                    d = h.sdoc.model_dump(mode="json", exclude={"revision"})
                    return ps.StoredSettings(ns, sm.SETTINGS_SCHEMA_VERSION, d, h.sdoc.revision)
                return h.sys_ns.get(ns)

            async def compare_and_set(
                self,
                *,
                namespace: str,
                schema_version: int,
                document: dict[str, Any],
                expected_revision: int,
            ) -> bool:
                cur = h.sys_ns.get(namespace)
                if (0 if cur is None else cur.revision) != expected_revision:
                    return False
                h.sys_ns[namespace] = ps.StoredSettings(
                    namespace, schema_version, dict(document), expected_revision + 1
                )
                return True

        class _PrjRepo:
            def __init__(self, _s: AsyncSession) -> None:
                pass

            async def get(self, *, project_id: UUID, namespace: str) -> ps.StoredSettings | None:
                if namespace == sm.SETTINGS_NAMESPACE:
                    if h.prev == 0 and h.pdoc == pm.ProjectSettingsDocument():
                        return None
                    d = h.pdoc.model_dump(mode="json", exclude={"revision"})
                    return ps.StoredSettings(namespace, sm.SETTINGS_SCHEMA_VERSION, d, h.prev)
                return h.prj_ns.get((project_id, namespace))

            async def compare_and_set(
                self,
                *,
                project_id: UUID,
                namespace: str,
                schema_version: int,
                overrides: dict[str, Any],
                expected_revision: int,
            ) -> bool:
                cur = h.prj_ns.get((project_id, namespace))
                if (0 if cur is None else cur.revision) != expected_revision:
                    return False
                h.prj_ns[(project_id, namespace)] = ps.StoredSettings(
                    namespace, schema_version, dict(overrides), expected_revision + 1
                )
                return True

        async def _noop(_s: AsyncSession) -> None:
            return None

        mp.setattr(svc, "begin_read_snapshot", _noop)
        mp.setattr(ss, "SettingsService", lambda _r: h)
        mp.setattr(ps, "SystemSettingsRepository", _SysRepo)
        mp.setattr(ps, "ProjectSettingsRepository", _PrjRepo)
        mp.setattr(ss, "SystemSettingsRepository", _SysRepo)
        mp.setattr(ss, "ProjectSettingsRepository", _PrjRepo)
        return svc.ModelRegistryService(h.repo, h.vault)


def _bind(**kw: Any) -> mr.CapabilityBindingUpdate:
    return mr.CapabilityBindingUpdate.model_validate(kw)


async def test_legacy_fallback_and_bidirectional_bridging(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy_cache = sm.SystemCacheDefaults(
        embedding_backend=cm.EmbeddingBackendKind.OPENAI_COMPAT,
        embedding_base_url="https://api.openai.com/v1",
        embedding_model="text-embedding-3-small",
        embedding_dimensions=1536,
        rerank_backend=cm.RerankBackendKind.TEI,
        rerank_base_url="http://localhost:8080",
        vault_revision=2,
    )
    h = _Harness(
        sdoc=sm.SystemSettingsDocument(revision=3, cache=legacy_cache),
        vault=_SessionVault({"cache.embedding.r2": "sk-legacy-1234567890"}),
    )
    reg = h.install(monkeypatch)
    cfg = await reg.get_system_models(_ADMIN)
    assert cfg.revision == 3
    assert cfg.vault_revision == 2
    assert cfg.embedding.provider_preset == "openai"
    assert cfg.embedding.deployment_mode == "cloud"
    assert cfg.embedding.api_key_configured is True
    assert cfg.embedding.api_key_hint == "****7890"
    assert cfg.embedding.vault_origin == "https://api.openai.com:443"
    assert cfg.rerank.provider_preset == "tei"
    assert cfg.rerank.deployment_mode == "self_hosted"
    assert cfg.rerank.vault_origin is None
    assert h.session_opens == 1
    saved = await reg.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=3,
            embedding=_bind(
                enabled=True,
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="text-embedding-3-large",
                dimensions=1024,
                timeout_ms=9000,
            ),
            llm=_bind(
                enabled=True,
                provider_preset="ollama",
                backend="openai_compat",
                base_url="http://localhost:11434/v1",
                model="llama3.2",
            ),
        ),
    )
    assert h.sdoc.cache.embedding_model == "text-embedding-3-large"
    assert h.sdoc.cache.embedding_dimensions == 1024
    assert saved.embedding.timeout_ms == 9000
    assert saved.llm is not None
    assert saved.llm.model == "llama3.2"
    # Simulate an unrelated system settings revision bump (metadata preserved).
    h.sdoc = h.sdoc.model_copy(update={"revision": h.sdoc.revision + 1})
    unchanged = await reg.get_system_models(_ADMIN)
    assert unchanged.embedding.timeout_ms == 9000
    assert unchanged.llm is not None
    # Simulate a legacy cache API write changing only embedding_model; llm stays intact.
    h.sdoc = h.sdoc.model_copy(
        update={
            "revision": h.sdoc.revision + 1,
            "cache": h.sdoc.cache.model_copy(update={"embedding_model": "text-embedding-ada-002"}),
        }
    )
    refreshed = await reg.get_system_models(_ADMIN)
    assert refreshed.embedding.model == "text-embedding-ada-002"
    assert refreshed.llm is not None
    assert refreshed.llm.model == "llama3.2"


async def test_vault_cas_qdrant_preservation_and_origin_tombstoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(vault=_SessionVault({"cache.qdrant.r0": "qdrant-secret-token"}))
    reg = h.install(monkeypatch)
    s1 = await reg.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=0,
            embedding=_bind(
                enabled=True,
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="text-embedding-3-small",
                api_key="sk-openai-1234567890",
            ),
            llm=_bind(
                enabled=True,
                provider_preset="openrouter",
                backend="openai_compat",
                base_url="https://openrouter.ai/api/v1",
                model="openai/gpt-4o-mini",
                api_key="sk-or-llm-9876543210",
            ),
        ),
    )
    assert s1.vault_revision == 1
    assert await h.vault.get("cache.qdrant.r1") == "qdrant-secret-token"
    assert await h.vault.get("cache.embedding.r1") == "sk-openai-1234567890"
    assert await h.vault.get("models.system.llm.r1") == "sk-or-llm-9876543210"
    assert s1.embedding.api_key_configured is True
    assert s1.llm is not None
    assert s1.llm.api_key_configured is True
    # Changing embedding origin without a new key tombstones embedding secret, keeps llm intact.
    s2 = await reg.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=s1.revision,
            embedding=_bind(
                enabled=True,
                provider_preset="custom",
                backend="openai_compat",
                base_url="https://evil.example.com/v1",
                model="text-embedding-3-small",
            ),
        ),
    )
    assert s2.vault_revision == 2
    assert s2.embedding.api_key_configured is False
    assert s2.embedding.vault_origin is None
    assert await h.vault.get("cache.embedding.r2") is None
    assert await h.vault.get("cache.qdrant.r2") == "qdrant-secret-token"
    assert s2.llm is not None
    assert s2.llm.api_key_configured is True
    # Stale revision and SecretSlotConflict map to 409 conflicts.
    with pytest.raises(ss.SettingsRevisionConflict):
        await reg.update_system_models(
            _ADMIN, mr.SystemModelsConfigUpdate(expected_revision=0, allow_private_endpoints=False)
        )
    h.vault.fail_slot = "cache.rerank.r3"
    with pytest.raises(ss.SettingsConflict):
        await reg.update_system_models(
            _ADMIN,
            mr.SystemModelsConfigUpdate(
                expected_revision=s2.revision,
                rerank=_bind(
                    enabled=True,
                    provider_preset="cohere",
                    backend="cohere_v2",
                    base_url="https://api.cohere.com",
                    api_key="co-123456789012",
                ),
            ),
        )


async def test_project_vault_tombstoning_and_rbac(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness()
    reg = h.install(monkeypatch)
    # Non-privileged user can set keyless local override, but cannot write secrets.
    p1 = await reg.update_project_models(
        _NO_PRIV,
        _PID,
        mr.ProjectModelsOverrideUpdate(
            expected_revision=0,
            rerank=_bind(
                enabled=True,
                provider_preset="tei",
                backend="tei",
                base_url="http://localhost:8080",
            ),
        ),
    )
    assert p1.rerank is not None
    assert p1.rerank.api_key_configured is False
    assert h.vault.writes == 0
    cohere_keyed = _bind(
        enabled=True,
        provider_preset="cohere",
        backend="cohere_v2",
        base_url="https://api.cohere.com",
        api_key="co-secret-123456",
    )
    with pytest.raises(AuthorizationDenied):
        await reg.update_project_models(
            _NO_PRIV,
            _PID,
            mr.ProjectModelsOverrideUpdate(expected_revision=p1.revision, rerank=cohere_keyed),
        )
    # Admin saves keyed rerank + project embedding override.
    p2 = await reg.update_project_models(
        _ADMIN,
        _PID,
        mr.ProjectModelsOverrideUpdate(
            expected_revision=p1.revision,
            rerank=cohere_keyed,
            embedding=_bind(
                enabled=True,
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="text-embedding-3-small",
                api_key="sk-proj-emb-123456",
            ),
        ),
    )
    assert p2.rerank is not None
    assert p2.rerank.api_key_configured is True
    assert p2.embedding is not None
    assert p2.embedding.api_key_configured is True
    assert h.pdoc.cache_models_rerank_vault_origin == "https://api.cohere.com:443"
    # Implicit origin-change tombstone requires CREDENTIALS_MANAGE_PRIVATE.
    with pytest.raises(AuthorizationDenied):
        await reg.update_project_models(
            _NO_PRIV,
            _PID,
            mr.ProjectModelsOverrideUpdate(
                expected_revision=p2.revision,
                rerank=_bind(
                    enabled=True,
                    provider_preset="custom",
                    backend="cohere_v2",
                    base_url="https://other.example.com",
                ),
            ),
        )
    p3 = await reg.update_project_models(
        _ADMIN,
        _PID,
        mr.ProjectModelsOverrideUpdate(expected_revision=p2.revision, rerank=None),
    )
    assert p3.rerank is None
    assert h.pdoc.cache_models_rerank_vault_origin is None
    assert p3.embedding is not None
    assert p3.embedding.api_key_configured is True


async def test_keyless_local_ssrf_and_zero_env_leakage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-must-never-leak-1234")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-env-must-never-leak")
    h = _Harness()
    reg = h.install(monkeypatch)
    saved = await reg.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=0,
            embedding=_bind(
                enabled=True,
                provider_preset="ollama",
                backend="openai_compat",
                base_url="http://localhost:11434/v1",
                model="nomic-embed-text",
                dimensions=768,
            ),
        ),
    )
    assert saved.embedding.api_key_configured is False
    assert h.vault.writes == 0
    _, sec, _ = await reg.resolve_effective_binding("embedding")
    assert sec is None
    probe_sec = await reg.resolve_probe_secret("embedding", target_url="http://localhost:11434/v1")
    assert probe_sec is None
    with pytest.raises(ss.SettingsValidationError, match="requires an active HTTP endpoint"):
        await reg.update_system_models(
            _ADMIN,
            mr.SystemModelsConfigUpdate(
                expected_revision=saved.revision,
                embedding=_bind(
                    enabled=True,
                    provider_preset="fastembed",
                    backend="fastembed",
                    api_key="sk-invalid-for-local",
                ),
            ),
        )
    with pytest.raises(ValueError, match="private") as priv_exc:
        await reg.update_system_models(
            _ADMIN,
            mr.SystemModelsConfigUpdate(
                expected_revision=saved.revision,
                allow_private_endpoints=False,
                rerank=_bind(
                    enabled=True,
                    provider_preset="tei",
                    backend="tei",
                    base_url="http://127.0.0.1:8080",
                ),
            ),
        )
    assert "cache endpoint" not in str(priv_exc.value).lower()
    locked_reg = svc.ModelRegistryService(h.repo, h.vault, allow_private_endpoints=False)
    assert (await locked_reg.get_system_models(_ADMIN)).allow_private_endpoints is False


async def test_secret_scrubbing_and_probe_secret_origin_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "sk-live-super+secret/token=99"
    raw = f"upstream error key={secret} url_enc={quote(secret, safe='')}"
    cleaned = svc.sanitize_model_error(raw, secrets=(secret,))
    assert secret not in cleaned
    assert quote(secret, safe="") not in cleaned
    assert (
        svc.sanitize_model_error("leaked sk-abcdefghijklmnopqrstuvwxyz012345")
        == "Model operation failed"
    )
    h = _Harness()
    reg = h.install(monkeypatch)
    await reg.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=0,
            embedding=_bind(
                enabled=True,
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="text-embedding-3-small",
                api_key="sk-openai-vault-9999",
            ),
        ),
    )
    assert (
        await reg.resolve_probe_secret("embedding", target_url="https://api.openai.com/v1/models")
        == "sk-openai-vault-9999"
    )
    assert (
        await reg.resolve_probe_secret("embedding", target_url="https://evil.example.com/v1/models")
        is None
    )
    assert (
        await reg.resolve_probe_secret(
            "embedding", inline_key=SecretStr("sk-inline-override-1111"), target_url="https://x.io"
        )
        == "sk-inline-override-1111"
    )
    # target_url=None must fail closed instead of reading system vault secret.
    assert await reg.resolve_probe_secret("embedding", target_url=None) is None
    # Project-scoped probes must never fall back to system vault secrets.
    assert (
        await reg.resolve_probe_secret(
            "embedding", target_url="https://api.openai.com/v1/models", project_id=_PID
        )
        is None
    )
    # Once the project configures its own override, project probes resolve only its own secret.
    await reg.update_project_models(
        _ADMIN,
        _PID,
        mr.ProjectModelsOverrideUpdate(
            expected_revision=0,
            embedding=_bind(
                enabled=True,
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="text-embedding-3-large",
                api_key="sk-proj-own-secret-7777",
            ),
        ),
    )
    assert (
        await reg.resolve_probe_secret(
            "embedding", target_url="https://api.openai.com/v1/models", project_id=_PID
        )
        == "sk-proj-own-secret-7777"
    )
    # resolve_probe_context returns effective binding & SSRF policy with zero vault reads.
    reads_before = h.vault.reads
    sys_ctx, sys_priv = await reg.resolve_probe_context("embedding")
    proj_ctx, proj_priv = await reg.resolve_probe_context("embedding", project_id=_PID)
    fallback_ctx, _ = await reg.resolve_probe_context("embedding", project_id=uuid4())
    assert h.vault.reads == reads_before
    assert sys_ctx is not None and sys_ctx.model == "text-embedding-3-small"
    assert proj_ctx is not None and proj_ctx.model == "text-embedding-3-large"
    assert fallback_ctx is not None and fallback_ctx.model == "text-embedding-3-small"
    assert sys_priv is True and proj_priv is True


async def test_capability_resolution_and_cache_runtime_wiring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness()
    reg = h.install(monkeypatch)
    s1 = await reg.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=0,
            embedding=_bind(
                enabled=True, provider_preset="fastembed", backend="fastembed", dimensions=384
            ),
            rerank=_bind(
                enabled=True, provider_preset="tei", backend="tei", base_url="http://localhost:8080"
            ),
            decisions=_bind(
                enabled=True,
                provider_preset="openrouter",
                backend="systemone_http",
                api_key="sk-or-dec-1234567890",
            ),
        ),
    )
    assert s1.embedding_fingerprint is not None
    emb_sys = await reg.resolve_embedder()
    rr_sys = await reg.resolve_reranker()
    clf_sys = await reg.resolve_decisions_classifier()
    assert isinstance(emb_sys, ce.FastEmbedAdapter)
    assert isinstance(rr_sys, cr.HttpRerankerAdapter)
    assert isinstance(clf_sys, cc.OpenRouterJevClassifierAdapter)
    # Project inherits system defaults, then explicitly disables rerank and overrides embedding.
    rr_inh = await reg.resolve_reranker(project_id=_PID)
    assert isinstance(rr_inh, cr.HttpRerankerAdapter)
    await reg.update_project_models(
        _ADMIN,
        _PID,
        mr.ProjectModelsOverrideUpdate(
            expected_revision=0,
            rerank=_bind(enabled=False, backend="none"),
            embedding=_bind(
                enabled=True,
                provider_preset="ollama",
                backend="openai_compat",
                base_url="http://localhost:11434/v1",
                model="nomic-embed-text",
                dimensions=768,
            ),
        ),
    )
    assert await reg.resolve_reranker(project_id=_PID) is None
    emb_p = await reg.resolve_embedder(project_id=_PID)
    assert isinstance(emb_p, ce.OpenAICompatibleEmbeddingAdapter)
    pol = cm.EffectiveCachePolicy(
        embedding_backend=cm.EmbeddingBackendKind.OPENAI_COMPAT,
        embedding_base_url="http://localhost:11434/v1",
        embedding_model="nomic-embed-text",
        rerank_backend=cm.RerankBackendKind.TEI,
        rerank_base_url="http://localhost:8080",
        classifier_backend=cm.ClassifierBackendKind.SYSTEMONE_HTTP,
    )
    assert svc.binding_from_cache_policy(pol, "decisions").timeout_ms == 3000
    mock_pol = cm.EffectiveCachePolicy(classifier_backend=cm.ClassifierBackendKind.SYSTEMONE_MOCK)
    mock_b = svc.binding_from_cache_policy(mock_pol, "decisions")
    assert mock_b.enabled is True
    assert mock_b.backend == "systemone_mock"
    assert mock_b.timeout_ms == 3000
    assert mock_b.vault_origin is None
    for res in (emb_sys, rr_sys, clf_sys, rr_inh, emb_p):
        await res.aclose()


async def test_semantic_cache_engine_propagates_models_policy_ssrf_and_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Models-namespace allow_private_endpoints and per-slot timeouts reach SemanticCacheEngine."""
    sys_settings = ps.StoredSettings(
        namespace=sm.SETTINGS_NAMESPACE,
        schema_version=sm.SETTINGS_SCHEMA_VERSION,
        document=sm.SystemSettingsDocument(
            cache=sm.SystemCacheDefaults(
                embedding_backend=cm.EmbeddingBackendKind.OPENAI_COMPAT,
                embedding_base_url="http://localhost:11434/v1",
                embedding_model="nomic-embed-text",
                rerank_backend=cm.RerankBackendKind.TEI,
                rerank_base_url="http://localhost:8080",
                classifier_backend=cm.ClassifierBackendKind.SYSTEMONE_HTTP,
                classifier_base_url="http://localhost:8090",
            )
        ).model_dump(mode="json", exclude={"revision"}),
        revision=1,
    )
    proj_settings = ps.StoredSettings(
        namespace=sm.SETTINGS_NAMESPACE,
        schema_version=sm.SETTINGS_SCHEMA_VERSION,
        document=pm.ProjectSettingsDocument(
            cache_models=pm.ProjectCacheModelOverrides(
                rerank_backend=cm.RerankBackendKind.TEI,
                rerank_base_url="http://localhost:8081",
            )
        ).model_dump(mode="json", exclude={"revision"}),
        revision=1,
    )
    sys_models = ps.StoredSettings(
        namespace=svc.MODELS_NAMESPACE,
        schema_version=svc.MODELS_SCHEMA_VERSION,
        document={
            "allow_private_endpoints": False,
            "slots": {
                "embedding": {"timeout_ms": 9000},
                "rerank": {"timeout_ms": 4200},
                "decisions": {"timeout_ms": 2100},
            },
            "legacy_snapshot": {
                "embedding": [
                    "openai_compat",
                    "http://localhost:11434/v1",
                    "nomic-embed-text",
                    512,
                    None,
                ],
                "rerank": ["tei", "http://localhost:8080", None, None, None],
                "decisions": ["systemone_http", "http://localhost:8090", None, None, None],
            },
        },
        revision=1,
    )
    proj_models = ps.StoredSettings(
        namespace=svc.MODELS_NAMESPACE,
        schema_version=svc.MODELS_SCHEMA_VERSION,
        document={
            "slots": {"rerank": {"timeout_ms": 7700}},
            "legacy_snapshot": {"rerank": ["tei", "http://localhost:8081", None, None, None]},
        },
        revision=1,
    )
    pol = ss.project_cache_policy_from_stored(
        proj_settings,
        sys_settings,
        project_id=_PID,
        system_models_stored=sys_models,
        project_models_stored=proj_models,
    )
    assert pol.allow_private_endpoints is False
    assert pol.embedding_timeout_ms == 9000
    assert pol.rerank_timeout_ms == 7700
    assert pol.classifier_timeout_ms == 2100
    assert svc.binding_from_cache_policy(pol, "embedding").timeout_ms == 9000
    assert svc.binding_from_cache_policy(pol, "rerank").timeout_ms == 7700
    assert svc.binding_from_cache_policy(pol, "decisions").timeout_ms == 2100

    # Cleared project override does not leak stale project timeout onto inherited system reranker.
    pol_cleared = ss.project_cache_policy_from_stored(
        None,
        sys_settings,
        project_id=_PID,
        system_models_stored=sys_models,
        project_models_stored=proj_models,
    )
    assert pol_cleared.rerank_timeout_ms == 4200

    # Stale system legacy_snapshot drops stale timeout_ms while preserving allow_private_endpoints.
    stale_sys_models = ps.StoredSettings(
        namespace=svc.MODELS_NAMESPACE,
        schema_version=svc.MODELS_SCHEMA_VERSION,
        document={
            **sys_models.document,
            "legacy_snapshot": {
                **sys_models.document["legacy_snapshot"],
                "embedding": ["tei", "http://old.local", None, 512, None],
            },
        },
        revision=1,
    )
    pol_stale = ss.project_cache_policy_from_stored(
        None, sys_settings, project_id=_PID, system_models_stored=stale_sys_models
    )
    assert pol_stale.allow_private_endpoints is False
    assert pol_stale.embedding_timeout_ms == 5000

    # Fast-read SQL single hop and execution_scope fast/session paths propagate models policy.
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "CREATE TABLE project_settings "
            "(project_id TEXT, namespace TEXT, schema_version INT, overrides TEXT, revision INT)"
        )
        conn.execute(
            "CREATE TABLE system_settings "
            "(namespace TEXT, schema_version INT, document TEXT, revision INT)"
        )
        for st in (proj_settings, proj_models):
            conn.execute(
                "INSERT INTO project_settings VALUES (?, ?, ?, ?, ?)",
                (str(_PID), st.namespace, st.schema_version, json.dumps(st.document), st.revision),
            )
        for st in (sys_settings, sys_models):
            conn.execute(
                "INSERT INTO system_settings VALUES (?, ?, ?, ?)",
                (st.namespace, st.schema_version, json.dumps(st.document), st.revision),
            )
        p_s, s_s, p_m, s_m, failed = fast_reads._read_trace_settings_sync(
            conn, project_id=_PID, namespace=sm.SETTINGS_NAMESPACE
        )
    finally:
        conn.close()
    assert not failed
    ctx = pm.ProjectContext(
        account_id=pm.DEFAULT_INSTALLATION_ACCOUNT_ID,
        project_id=_PID,
        principal=pm.HumanPrincipal(user_id=_UID, session_id=_UID),
        effective_permissions=frozenset(),
        policy_revision=1,
    )
    fast_pol = exec_scope._cache_policy_from_boundary(
        fast_reads.FastBoundaryRead(ctx, pm.ProjectStatus.ACTIVE, None, p_s, s_s, False, p_m, s_m)
    )
    assert fast_pol.allow_private_endpoints is False
    assert (fast_pol.embedding_timeout_ms, fast_pol.rerank_timeout_ms) == (9000, 7700)
    assert fast_pol.classifier_timeout_ms == 2100

    class _FakeScopedRepo:
        def __init__(self, _session: object, *, context: object) -> None:
            _ = context

        def settings(self, ns: str) -> object:
            val = proj_models if ns == svc.MODELS_NAMESPACE else proj_settings

            class _Reader:
                async def read(self) -> ps.StoredSettings:
                    return val

            return _Reader()

    class _FakeSysRepo:
        def __init__(self, _session: object) -> None:
            pass

        async def get(self, ns: str) -> ps.StoredSettings:
            return sys_models if ns == svc.MODELS_NAMESPACE else sys_settings

    monkeypatch.setattr(exec_scope, "ProjectScopedRepository", _FakeScopedRepo)
    monkeypatch.setattr(exec_scope, "SystemSettingsRepository", _FakeSysRepo)
    _trace_pol, sess_pol = await exec_scope._policies_in_session(cast(AsyncSession, object()), ctx)
    assert sess_pol.allow_private_endpoints is False
    assert (sess_pol.embedding_timeout_ms, sess_pol.rerank_timeout_ms) == (9000, 7700)
    assert sess_pol.classifier_timeout_ms == 2100

    # Runtime keys change when models-namespace allow_private_endpoints or timeout_ms changes.
    pol_open = pol.model_copy(update={"allow_private_endpoints": True})
    assert sem_core.compute_core_runtime_key(pol) != sem_core.compute_core_runtime_key(pol_open)
    assert sem_core.compute_aux_runtime_key(pol) != sem_core.compute_aux_runtime_key(pol_open)
    assert sem_core.compute_core_runtime_key(pol_open) != sem_core.compute_core_runtime_key(
        pol_open.model_copy(update={"embedding_timeout_ms": 12000})
    )
    assert sem_core.compute_aux_runtime_key(pol_open) != sem_core.compute_aux_runtime_key(
        pol_open.model_copy(update={"rerank_timeout_ms": 12000})
    )

    # SemanticCacheEngine rejects private adapters when models-namespace allow_private is False,
    # and constructs them with propagated timeouts when allow_private is True.
    engine = sem.SemanticCacheEngine(
        cast(pc.ExactDocumentCacheStore, object()), allow_private_endpoints=True
    )
    try:
        async with engine._runtime_lease(pol) as blocked:
            assert blocked is not None
            assert blocked.embedder is None
            assert blocked.reranker is None
            assert blocked.classifier is None
        async with engine._runtime_lease(pol_open) as active:
            assert active is not None
            assert isinstance(active.embedder, ce.OpenAICompatibleEmbeddingAdapter)
            assert isinstance(active.reranker, cr.HttpRerankerAdapter)
            assert isinstance(active.classifier, cc.OpenRouterJevClassifierAdapter)
            assert active.embedder._timeout.read == 9.0
            assert active.reranker._timeout.read == 7.7
            assert active.classifier._timeout.read == 2.1
        pol_off = cm.EffectiveCachePolicy(
            embedding_backend=cm.EmbeddingBackendKind.NONE,
            rerank_backend=cm.RerankBackendKind.NONE,
            classifier_backend=cm.ClassifierBackendKind.HEURISTIC,
        )
        async with engine._runtime_lease(pol_off) as disabled:
            assert disabled is not None
            assert disabled.embedder is None
            assert disabled.reranker is None
            assert disabled.classifier is None
    finally:
        await engine.aclose()


async def test_keyless_updates_and_legacy_project_reset_tombstone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) Keyless URL/port change + same-URL metadata edit with secret_store=None and _NO_PRIV.
    h_none = _Harness(no_store=True)
    reg_none = h_none.install(monkeypatch)
    p1 = await reg_none.update_project_models(
        _NO_PRIV,
        _PID,
        mr.ProjectModelsOverrideUpdate(
            expected_revision=0,
            rerank=_bind(
                enabled=True,
                provider_preset="tei",
                backend="tei",
                base_url="http://localhost:8080",
            ),
        ),
    )
    assert p1.vault_revision == 0
    assert p1.rerank is not None
    assert p1.rerank.vault_origin is None
    p2 = await reg_none.update_project_models(
        _NO_PRIV,
        _PID,
        mr.ProjectModelsOverrideUpdate(
            expected_revision=p1.revision,
            rerank=_bind(
                enabled=True,
                provider_preset="tei",
                backend="tei",
                base_url="http://localhost:8081",
            ),
        ),
    )
    assert p2.vault_revision == 0
    assert p2.rerank is not None
    assert p2.rerank.base_url == "http://localhost:8081"
    assert p2.rerank.vault_origin is None
    p3 = await reg_none.update_project_models(
        _NO_PRIV,
        _PID,
        mr.ProjectModelsOverrideUpdate(
            expected_revision=p2.revision,
            rerank=_bind(
                enabled=True,
                provider_preset="tei",
                backend="tei",
                base_url="http://localhost:8081",
                timeout_ms=9000,
            ),
        ),
    )
    assert p3.vault_revision == 0
    assert p3.rerank is not None
    assert p3.rerank.timeout_ms == 9000
    assert p3.rerank.vault_origin is None
    # Keyless system update with secret_store=None also never fabricates vault_origin or bumps.
    s1 = await reg_none.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=0,
            embedding=_bind(
                enabled=True,
                provider_preset="ollama",
                backend="openai_compat",
                base_url="http://localhost:11434/v1",
                model="nomic-embed-text",
            ),
        ),
    )
    s2 = await reg_none.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=s1.revision,
            embedding=_bind(
                enabled=True,
                provider_preset="ollama",
                backend="openai_compat",
                base_url="http://localhost:11435/v1",
                model="nomic-embed-text",
            ),
        ),
    )
    assert s2.vault_revision == 0
    assert s2.embedding.vault_origin is None
    # 2) Resetting a legacy project slot whose vault_origin was None while a secret exists
    #    must tombstone the secret and enforce CREDENTIALS_MANAGE_PRIVATE.
    legacy_slot = f"cache.project.{_PID}.rerank.r0"
    h_leg = _Harness(
        pdoc=pm.ProjectSettingsDocument(
            cache_models=pm.ProjectCacheModelOverrides(
                rerank_backend=cm.RerankBackendKind.COHERE_V2,
                rerank_base_url="https://api.cohere.com",
            ),
            cache_models_vault_revision=0,
            cache_models_rerank_vault_origin=None,
        ),
        vault=_SessionVault({legacy_slot: "co-legacy-secret-1234"}),
    )
    reg_leg = h_leg.install(monkeypatch)
    with pytest.raises(AuthorizationDenied):
        await reg_leg.update_project_models(
            _NO_PRIV,
            _PID,
            mr.ProjectModelsOverrideUpdate(expected_revision=0, rerank=None),
        )
    assert h_leg.vault is not None
    assert await h_leg.vault.get(legacy_slot) == "co-legacy-secret-1234"
    cleared = await reg_leg.update_project_models(
        _ADMIN,
        _PID,
        mr.ProjectModelsOverrideUpdate(expected_revision=0, rerank=None),
    )
    assert cleared.rerank is None
    assert cleared.vault_revision == 1
    assert await h_leg.vault.get(legacy_slot) is None
    assert await h_leg.vault.get(f"cache.project.{_PID}.rerank.r1") is None


async def test_single_snapshot_reads_and_retry_safety(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness()
    reg = h.install(monkeypatch)
    h.session_opens = 0
    await reg.get_project_models(_ADMIN, _PID)
    assert h.session_opens == 1
    # Simulated SQLITE_BUSY retry must clear stale closure capture and return committed attempt.
    h.sys_ns[svc.MODELS_NAMESPACE] = ps.StoredSettings(
        svc.MODELS_NAMESPACE, 1, {"allow_private_endpoints": False, "slots": {}}, 1
    )

    def _flip_sys() -> None:
        h.sys_ns[svc.MODELS_NAMESPACE] = ps.StoredSettings(
            svc.MODELS_NAMESPACE, 1, {"allow_private_endpoints": True, "slots": {}}, 1
        )

    h.retry_hook = _flip_sys
    s1 = await reg.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=0,
            embedding=_bind(
                enabled=True,
                provider_preset="openai",
                backend="openai_compat",
                base_url="https://api.openai.com/v1",
                model="text-embedding-3-small",
            ),
        ),
    )
    assert s1.revision == 1
    assert s1.allow_private_endpoints is True

    def _flip_prj() -> None:
        h.sdoc = h.sdoc.model_copy(
            update={"cache": h.sdoc.cache.model_copy(update={"embedding_model": "fresh-model"})}
        )

    h.retry_hook = _flip_prj
    p1 = await reg.update_project_models(
        _ADMIN,
        _PID,
        mr.ProjectModelsOverrideUpdate(
            expected_revision=0,
            rerank=_bind(
                enabled=True,
                provider_preset="tei",
                backend="tei",
                base_url="http://localhost:8080",
            ),
        ),
    )
    assert p1.revision == 1
    assert p1.system_defaults is not None
    assert p1.system_defaults.embedding.model == "fresh-model"
