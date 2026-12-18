"""Unit tests for the shared Model & Intelligence Registry core contracts and service."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any, cast
from urllib.parse import quote
from uuid import UUID, uuid4

import pytest
from pydantic import SecretStr, ValidationError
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
from polyweb.persistence import settings as ps
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_runtime as rt
from polyweb.services import model_registry as svc
from polyweb.services import settings as ss
from polyweb.services.authorization import AuthorizationDenied

type _Doc = sm.SystemSettingsDocument
type _Tx = tuple[dict[str, str], set[str]]
type _Hook = Callable[[AsyncSession, _Doc, _Doc | None], Awaitable[None]]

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
        self.slots, self.tombstones, self.writes = dict(initial or {}), set[str](), 0
        self.fail_slot: str | None = None

    async def get(self, name: str) -> str | None:
        return None if name in self.tombstones else self.slots.get(name)

    async def set(self, name: str, value: str) -> None:
        self.writes, self.slots[name] = self.writes + 1, value

    async def delete(self, name: str) -> None:
        self.writes += 1

    async def get_in_session(self, s: AsyncSession, name: str) -> str | None:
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
    ) -> None:
        self.sdoc = sdoc or sm.SystemSettingsDocument(revision=0)
        self.pdoc = pdoc or pm.ProjectSettingsDocument()
        self.prev = 0
        self.vault = vault if vault is not None else _SessionVault()
        self.sys_ns: dict[str, ps.StoredSettings] = {}
        self.prj_ns: dict[tuple[UUID, str], ps.StoredSettings] = {}
        self.repo = cast(SQLiteRepository, self)
        self.priv_allowed = True

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, ({}, set()))

    async def get_system_settings(self, _actor: UserPrincipal) -> _Doc:
        return self.sdoc

    async def update_system_settings(
        self, _actor: UserPrincipal, upd: sm.SystemSettingsUpdate, **kw: object
    ) -> _Doc:
        if upd.expected_revision != self.sdoc.revision:
            raise ss.SettingsRevisionConflict()
        bump = bool(kw.get("bump_cache_vault_revision"))
        hook = cast(_Hook | None, kw.get("before_commit"))
        prev = self.sdoc
        nc = upd.cache.model_copy(update={"vault_revision": prev.cache.vault_revision + int(bump)})
        nxt = prev.model_copy(update={"revision": prev.revision + 1, "cache": nc})
        tx: _Tx = ({}, set())
        if hook is not None:
            await hook(cast(AsyncSession, tx), nxt, prev if prev.revision > 0 else None)
        self.vault.commit(tx)
        self.sdoc = nxt
        return nxt

    async def get_project_settings_document(
        self, _actor: UserPrincipal, _pid: UUID
    ) -> tuple[pm.ProjectSettingsDocument, int, _Doc]:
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
        tx: _Tx = ({}, set())
        nxt, _ = await transform(cast(AsyncSession, tx), self.pdoc, _req)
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

        async def _allow(_r: SQLiteRepository, _p: UserPrincipal) -> None:
            return None

        mp.setattr(svc, "begin_read_snapshot", _noop)
        mp.setattr(ss, "SettingsService", lambda _r: h)
        mp.setattr(ps, "SystemSettingsRepository", _SysRepo)
        mp.setattr(ps, "ProjectSettingsRepository", _PrjRepo)
        mp.setattr("polyweb.services.cache_admin.require_system_write", _allow)
        return svc.ModelRegistryService(h.repo, h.vault)


def _bind(**kw: Any) -> mr.CapabilityBindingUpdate:
    return mr.CapabilityBindingUpdate.model_validate(kw)


def test_presets_and_domain_contracts() -> None:
    expected = {
        "openrouter",
        "google_gemini",
        "openai",
        "cohere",
        "jina",
        "voyage",
        "ollama",
        "vllm",
        "lm_studio",
        "tei",
        "fastembed",
        "local_systemone",
        "custom",
    }
    assert {p.id for p in mr.MODEL_PROVIDER_PRESETS} == expected
    assert mr.get_provider_preset("openrouter").protocol_for("decisions") == "systemone_http"
    assert mr.get_provider_preset("cohere").protocol_for("rerank") == "cohere_v2"
    assert mr.get_provider_preset("ollama").supports_keyless is True
    assert mr.get_provider_preset("openai").requires_api_key is True
    assert all(not hasattr(p, "models") for p in mr.MODEL_PROVIDER_PRESETS)
    assert mr.make_api_key_hint(None) is None
    assert mr.make_api_key_hint("short") == "****"
    assert mr.make_api_key_hint("sk-proj-1234567890abcd") == "****abcd"
    assert svc.model_vault_slot_name("embedding", 2) == "cache.embedding.r2"
    assert svc.model_vault_slot_name("decisions", 1) == "cache.classifier.r1"
    assert svc.model_vault_slot_name("llm", 3) == "models.system.llm.r3"
    assert (
        svc.model_vault_slot_name("rerank", 1, project_id=_PID) == f"cache.project.{_PID}.rerank.r1"
    )
    assert (
        svc.model_vault_slot_name("embedding", 2, project_id=_PID)
        == f"models.project.{_PID}.embedding.r2"
    )
    with pytest.raises(ValueError, match="invalid capability slot"):
        svc.model_vault_slot_name("bogus", 0)
    upd = _bind(
        enabled=True,
        provider_preset="ollama",
        backend="openai_compat",
        base_url="http://localhost:11434/v1",
        api_key="sk-123456789012",
    )
    assert upd.deployment_mode == "local"
    with pytest.raises(ValidationError) as err:
        _bind(api_key="sk-secret-with space")
    assert "sk-secret-with space" not in str(err.value)
    with pytest.raises(ValidationError):
        _bind(api_key=SecretStr("sk-123456789012"), clear_api_key=True)
    with pytest.raises(ValidationError):
        mr.SystemModelsConfigUpdate(expected_revision=0)
    with pytest.raises(ValidationError):
        mr.SystemModelsConfigUpdate(
            expected_revision=0, rerank=_bind(enabled=True, backend="fastembed")
        )
    with pytest.raises(ValidationError):
        mr.ProjectModelsOverrideUpdate(
            expected_revision=0, rerank=_bind(enabled=True, backend="tei", dimensions=512)
        )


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
    assert cfg.rerank.provider_preset == "tei"
    assert cfg.rerank.deployment_mode == "self_hosted"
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
    with pytest.raises(ValueError, match="private"):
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
    # Cache runtime delegates cleanly to Model Registry binding builders.
    pol = cm.EffectiveCachePolicy(
        embedding_backend=cm.EmbeddingBackendKind.OPENAI_COMPAT,
        embedding_base_url="http://localhost:11434/v1",
        embedding_model="nomic-embed-text",
        rerank_backend=cm.RerankBackendKind.TEI,
        rerank_base_url="http://localhost:8080",
        classifier_backend=cm.ClassifierBackendKind.SYSTEMONE_HTTP,
    )
    c_emb = rt.build_cache_embedder(pol)
    c_rr = rt.build_cache_reranker(pol)
    c_clf = rt.build_cache_classifier(pol, "sk-or-123")
    assert isinstance(c_emb, ce.OpenAICompatibleEmbeddingAdapter)
    assert isinstance(c_rr, cr.HttpRerankerAdapter)
    assert isinstance(c_clf, cc.OpenRouterJevClassifierAdapter)
    for res in (emb_sys, rr_sys, clf_sys, rr_inh, emb_p, c_emb, c_rr, c_clf):
        await res.aclose()
