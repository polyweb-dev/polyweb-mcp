"""Unit tests for cache_admin connection probes and vault secret resolution."""

from __future__ import annotations

from typing import cast
from uuid import uuid4

import pytest
from pydantic import SecretStr

from polyweb.models.cache import (
    CacheBackendKind,
    ClassifierBackendKind,
    EmbeddingBackendKind,
    RerankBackendKind,
)
from polyweb.models.cache_admin import (
    CacheConnectionTestRequest,
    CacheSystemConfigUpdate,
    CacheTestTarget,
)
from polyweb.models.settings import (
    SystemCacheDefaults,
    SystemSettingsDocument,
    SystemSettingsUpdate,
)
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin
from polyweb.services.cache_semantic import vault_slot_name
from polyweb.services.cache_service import CacheService


class _FakeSecretStore:
    def __init__(self, values: dict[str, str] | None = None) -> None:
        self._values = dict(values or {})

    async def get(self, key: str) -> str | None:
        return self._values.get(key)

    async def set(self, key: str, value: str) -> None:
        self._values[key] = value

    async def delete(self, key: str) -> None:
        self._values.pop(key, None)


class _StubEmbeddingProvider:
    def __init__(self, result: tuple[bool, int | None, str]) -> None:
        self._result = result
        self.closed = False

    async def probe(
        self, *, configured_dimensions: int | None = None
    ) -> tuple[bool, int | None, str]:
        del configured_dimensions
        return self._result

    async def aclose(self) -> None:
        self.closed = True


class _StubRerankProvider:
    def __init__(self, result: tuple[bool, str]) -> None:
        self._result = result
        self.closed = False

    async def probe(self) -> tuple[bool, str]:
        return self._result

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_probe_embedding_covers_none_missing_url_and_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = SystemCacheDefaults(vault_revision=2, embedding_base_url="http://tei:8081")
    ok_none, det_none, cfg_none, msg_none = await cache_admin._probe_embedding(
        CacheConnectionTestRequest(target=CacheTestTarget.EMBEDDING),
        saved,
        None,
    )
    assert ok_none is False
    assert det_none is None
    assert cfg_none == saved.embedding_dimensions
    assert "none" in msg_none

    ok_missing, _, _, msg_missing = await cache_admin._probe_embedding(
        CacheConnectionTestRequest(
            target=CacheTestTarget.EMBEDDING,
            embedding_backend=EmbeddingBackendKind.TEI,
            embedding_base_url=None,
        ),
        SystemCacheDefaults(),
        _FakeSecretStore(),
    )
    assert ok_missing is False
    assert "base URL" in msg_missing

    stub = _StubEmbeddingProvider((True, 512, "TEI healthy"))
    captured: dict[str, object] = {}

    def _fake_build(**kwargs: object) -> _StubEmbeddingProvider:
        captured.update(kwargs)
        return stub

    monkeypatch.setattr(cache_admin, "build_embedding_provider", _fake_build)
    ok_live, detected, dims, detail = await cache_admin._probe_embedding(
        CacheConnectionTestRequest(
            target=CacheTestTarget.EMBEDDING,
            embedding_backend=EmbeddingBackendKind.TEI,
            embedding_base_url="http://tei:8081",
            embedding_model="jina-v2-small",
            embedding_dimensions=512,
            embedding_api_key=SecretStr(" inline-key "),
        ),
        saved,
        _FakeSecretStore({vault_slot_name("embedding", 2): "vault-key"}),
    )
    assert (ok_live, detected, dims, detail) == (True, 512, 512, "TEI healthy")
    assert captured["api_key"] == "inline-key"
    assert stub.closed is True


@pytest.mark.asyncio
async def test_probe_rerank_covers_none_missing_url_same_origin_and_override_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = SystemCacheDefaults(vault_revision=3, rerank_base_url="http://rerank:8082")
    ok_none, msg_none = await cache_admin._probe_rerank(
        CacheConnectionTestRequest(target=CacheTestTarget.RERANK),
        saved,
        None,
    )
    assert ok_none is False and "none" in msg_none

    ok_missing, msg_missing = await cache_admin._probe_rerank(
        CacheConnectionTestRequest(
            target=CacheTestTarget.RERANK,
            rerank_backend=RerankBackendKind.TEI,
            rerank_base_url=None,
        ),
        SystemCacheDefaults(),
        _FakeSecretStore(),
    )
    assert ok_missing is False and "base URL" in msg_missing

    stub = _StubRerankProvider((True, "TEI reranker healthy"))
    captured: dict[str, object] = {}

    def _fake_build(**kwargs: object) -> _StubRerankProvider:
        captured.update(kwargs)
        return stub

    monkeypatch.setattr(cache_admin, "build_reranker_provider", _fake_build)
    store = _FakeSecretStore({vault_slot_name("rerank", 3): "vault-rerank-key"})

    # Same origin reuses stored vault key
    ok_live, detail = await cache_admin._probe_rerank(
        CacheConnectionTestRequest(
            target=CacheTestTarget.RERANK,
            rerank_backend=RerankBackendKind.COHERE_V2,
            rerank_base_url="http://rerank:8082/v2",
            rerank_model="ms-marco",
        ),
        saved,
        store,
    )
    assert (ok_live, detail) == (True, "TEI reranker healthy")
    assert captured["api_key"] == "vault-rerank-key"
    assert stub.closed is True

    # Different origin MUST NOT receive stored vault key
    captured.clear()
    await cache_admin._probe_rerank(
        CacheConnectionTestRequest(
            target=CacheTestTarget.RERANK,
            rerank_backend=RerankBackendKind.COHERE_V2,
            rerank_base_url="http://other-host:8082/v2",
        ),
        saved,
        store,
    )
    assert captured["api_key"] is None


@pytest.mark.asyncio
async def test_probe_classifier_and_qdrant_missing_url() -> None:
    saved = SystemCacheDefaults()
    ok_h, msg_h = await cache_admin._probe_classifier(
        CacheConnectionTestRequest(
            target=CacheTestTarget.CLASSIFIER,
            classifier_backend=ClassifierBackendKind.HEURISTIC,
        ),
        saved,
        None,
    )
    assert ok_h is True and "heuristic" in msg_h.lower()

    ok_m, msg_m = await cache_admin._probe_classifier(
        CacheConnectionTestRequest(
            target=CacheTestTarget.CLASSIFIER,
            classifier_backend=ClassifierBackendKind.SYSTEMONE_MOCK,
        ),
        saved,
        None,
    )
    assert ok_m is True and "SystemOne" in msg_m

    ok_http_blank, msg_http_blank = await cache_admin._probe_classifier(
        CacheConnectionTestRequest(
            target=CacheTestTarget.CLASSIFIER,
            classifier_backend=ClassifierBackendKind.SYSTEMONE_HTTP,
            classifier_base_url=None,
        ),
        saved,
        None,
    )
    assert ok_http_blank is False and "base URL" in msg_http_blank

    class _DummyCache:
        class bundle:
            semantic = None

    ok_q, msg_q = await cache_admin._probe_vector_store(
        CacheConnectionTestRequest(
            target=CacheTestTarget.VECTOR_STORE,
            backend=CacheBackendKind.QDRANT,
            qdrant_url=None,
        ),
        saved,
        cast(CacheService, _DummyCache()),
        None,
    )
    assert ok_q is False and "Qdrant URL" in msg_q


@pytest.mark.asyncio
async def test_update_system_cache_config_fallback_store_rotates_and_clears_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = SystemSettingsDocument(
        revision=1,
        cache=SystemCacheDefaults(
            embedding_backend=EmbeddingBackendKind.TEI,
            embedding_model="bge-small",
            embedding_dimensions=384,
            vault_revision=0,
        ),
    )

    class _FakeSettingsService:
        def __init__(self, _repo: object) -> None:
            self._doc = doc

        async def get_system_settings(self, _principal: UserPrincipal) -> SystemSettingsDocument:
            return self._doc

        async def update_system_settings(
            self,
            _principal: UserPrincipal,
            update: SystemSettingsUpdate,
            *,
            bump_cache_vault_revision: bool = False,
            before_commit: object = None,
        ) -> SystemSettingsDocument:
            del before_commit
            assert update.cache is not None
            next_vault_rev = self._doc.cache.vault_revision + (
                1 if bump_cache_vault_revision else 0
            )
            self._doc = self._doc.model_copy(
                update={
                    "revision": self._doc.revision + 1,
                    "cache": update.cache.model_copy(update={"vault_revision": next_vault_rev}),
                }
            )
            return self._doc

    monkeypatch.setattr(cache_admin, "SettingsService", _FakeSettingsService)
    principal = UserPrincipal(
        id=uuid4(),
        email="admin@example.com",
        session_id=uuid4(),
        is_active=True,
        is_verified=True,
    )
    store = _FakeSecretStore({vault_slot_name("qdrant", 0): "existing-qdrant-key"})
    resp = await cache_admin.update_system_cache_config(
        cast(SQLiteRepository, object()),
        store,
        principal,
        CacheSystemConfigUpdate(
            expected_revision=1,
            config=SystemCacheDefaults(
                embedding_backend=EmbeddingBackendKind.TEI,
                embedding_model="bge-large",
                embedding_dimensions=1024,
            ),
            embedding_api_key=SecretStr("new-embed-key"),
            clear_rerank_api_key=True,
        ),
    )
    assert resp.revision == 2
    assert resp.config.vault_revision == 1
    assert resp.namespace_reset_notice is True
    assert resp.secrets.qdrant_configured is True
    assert resp.secrets.embedding_configured is True
    assert resp.secrets.rerank_configured is False
    assert await store.get(vault_slot_name("qdrant", 1)) == "existing-qdrant-key"
    assert await store.get(vault_slot_name("embedding", 1)) == "new-embed-key"
