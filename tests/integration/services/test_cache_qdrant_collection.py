"""Integration test for fingerprint-scoped Qdrant collection resolution and probes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from polyweb.infrastructure.cryptography import MasterKey, SecretCodec
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models.settings import SystemCacheDefaults
from polyweb.services import cache_admin, cache_admin_probes
from polyweb.services.cache_policy import resolve_qdrant_collection_name
from tests.fixtures.alpha_fixtures import bootstrap_fresh_alpha
from tests.fixtures.auth import temp_principal


def _test_vault(repository: Any) -> EncryptedDbSecretStore:
    return EncryptedDbSecretStore(repository, SecretCodec(MasterKey(b"p" * 32)))


@pytest.mark.asyncio
async def test_qdrant_effective_collection_config_and_probe(tmp_path: Path) -> None:
    boot = await bootstrap_fresh_alpha(tmp_path / "qdrant-fp.db")
    vault = _test_vault(boot.repository)
    admin = temp_principal(boot.admin_user)
    seen_paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_paths.append(req.url.path)
        if req.url.path == "/readyz":
            return httpx.Response(200, text="ready")
        return httpx.Response(200, json={"result": {"points_count": 4}})

    try:
        # SQLite backend returns effective_qdrant_collection=None.
        cfg0 = await cache_admin.get_system_cache_config(boot.repository, vault, admin)
        assert cfg0.effective_qdrant_collection is None

        # Switch to Qdrant + OpenAI-compat embeddings -> effective_qdrant_collection is fp-scoped.
        updated = await cache_admin.update_system_cache_config(
            boot.repository,
            vault,
            admin,
            ca.CacheSystemConfigUpdate(
                expected_revision=cfg0.revision,
                config=SystemCacheDefaults(
                    backend=cm.CacheBackendKind.QDRANT,
                    qdrant_url="https://qdrant.example",
                    qdrant_collection="poly_cache",
                    embedding_backend=cm.EmbeddingBackendKind.OPENAI_COMPAT,
                    embedding_base_url="https://embed.example/v1",
                    embedding_model="text-embedding-3-small",
                    embedding_dimensions=512,
                ),
            ),
            allow_private_endpoints=False,
        )
        assert updated.embedding_fingerprint is not None
        want_col = resolve_qdrant_collection_name("poly_cache", updated.embedding_fingerprint)
        assert updated.effective_qdrant_collection == want_col

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as hc:
            probe = await cache_admin_probes.test_connection(
                boot.repository,
                vault,
                admin,
                ca.CacheConnectionTestRequest(target=ca.CacheTestTarget.VECTOR_STORE),
                allow_private_endpoints=False,
                http_client=hc,
            )
        assert probe.ok is True
        assert f"/collections/{want_col}" in seen_paths
        assert want_col in probe.detail
    finally:
        await boot.repository.close()
