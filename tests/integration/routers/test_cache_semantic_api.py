"""Integration tests for PR 2 cache admin config, connection probes, entries, and SystemOne."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from polyweb.configuration.config import get_settings
from polyweb.infrastructure.encrypted_store import EncryptedDbSecretStore, load_secret_codec
from polyweb.models.contracts import (
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.projects import ProjectMemberAdd
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.cache_semantic import VAULT_SLOT_QDRANT
from polyweb.services.monitoring import clear_quota_poll_cache
from polyweb.services.projects import ProjectService
from polyweb.services.provider_runtime import clear_config_cache
from tests.fixtures.a2_execution import RecordingAdapter
from tests.fixtures.auth import (
    TEMP_PASSWORD,
    create_temp_user,
    raw_auth_headers,
    temp_email,
    temp_principal,
)
from tests.fixtures.execution import install_adapter_map, seed_execution_project
from tests.fixtures.latency import drain_background_tasks, seed_latency_pools, seed_repository
from tests.fixtures.latency_servers import lift_repository_rate_windows


def _make_adapter() -> RecordingAdapter:
    adapter = RecordingAdapter("exa")

    async def _search(self: RecordingAdapter, request: SearchRequest) -> SearchResponse:
        now = datetime.now(UTC)
        return SearchResponse(
            query=request.query,
            provider=self.name,
            results=[
                SearchResult(
                    title=f"Guide to {request.query}",
                    url="https://docs.example.com/guide",
                    snippet=f"Explanation for {request.query}.",
                    source=self.name,
                )
            ],
            usage=UsageEvent(
                provider=self.name,
                operation=UsageOperation.SEARCH,
                units=Decimal("1"),
                unit_kind=UnitKind.REQUEST,
                display_unit="request",
                observed_at=now,
                latency_ms=30,
                status=UsageStatus.SUCCESS,
            ),
        )

    adapter.search_handler = _search
    return adapter


async def _login(client: httpx.AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post("/auth/jwt/login", data={"username": email, "password": TEMP_PASSWORD})
    assert resp.status_code == 200, resp.text
    return raw_auth_headers(resp.json()["access_token"])


@pytest.mark.asyncio
async def test_system_cache_config_vault_keys_probes_systemone_and_entries(
    tmp_path: Path, auth_secret: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    del auth_secret
    clear_config_cache()
    clear_quota_poll_cache()
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "cache-pr2-integration-secret")
    get_settings.cache_clear()

    repository = await SQLiteRepository.open(tmp_path / "cache-pr2.db")
    adapter = _make_adapter()
    try:
        await seed_repository(repository, ["exa"])
        await lift_repository_rate_windows(repository, ["exa"])
        store = EncryptedDbSecretStore(repository, load_secret_codec(get_settings()))
        secrets: dict[str, str] = {}
        install_adapter_map(monkeypatch, [adapter], secrets=secrets)
        app = create_app([adapter], repository=repository, secret_store=store)

        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            admin = await create_temp_user(repository, temp_email("pr2-admin"), system_admin=True)
            admin_headers = await _login(client, admin.email)
            member = await create_temp_user(repository, temp_email("pr2-member"))
            member_headers = await _login(client, member.email)

            seeded = await seed_execution_project(repository, user_id=admin.id)
            pid = seeded.project_id
            await seed_latency_pools(
                repository,
                project_id=pid,
                actor_id=admin.id,
                store=store,
                providers=("exa",),
                secrets=secrets,
            )
            await ProjectService(repository).add_member(
                temp_principal(admin), pid, ProjectMemberAdd(user_id=member.id)
            )

            # 1) Non-admin cannot read or update system cache config or test connection
            assert (
                await client.get("/api/v1/system/cache/config", headers=member_headers)
            ).status_code == 403
            assert (
                await client.post(
                    "/api/v1/system/cache/test-connection",
                    headers=member_headers,
                    json={"target": "vector_store"},
                )
            ).status_code == 403

            # 2) Admin reads default config, updates model + vault key without secret leak
            cfg0 = (await client.get("/api/v1/system/cache/config", headers=admin_headers)).json()
            assert cfg0["config"]["backend"] == "sqlite"
            assert cfg0["secrets"]["qdrant_configured"] is False

            updated = await client.put(
                "/api/v1/system/cache/config",
                headers=admin_headers,
                json={
                    "expected_revision": cfg0["revision"],
                    "config": {
                        **cfg0["config"],
                        "embedding_backend": "openai_compat",
                        "embedding_base_url": "http://127.0.0.1:8081",
                        "embedding_model": "jinaai/jina-embeddings-v2-small-en",
                        "embedding_dimensions": 512,
                        "classifier_backend": "systemone_mock",
                    },
                    "qdrant_api_key": "super-secret-qdrant-token",
                },
            )
            assert updated.status_code == 200, updated.text
            u1 = updated.json()
            assert u1["secrets"]["qdrant_configured"] is True
            assert "super-secret-qdrant-token" not in updated.text
            assert await store.get(VAULT_SLOT_QDRANT) == "super-secret-qdrant-token"
            fp1 = u1["embedding_fingerprint"]
            assert fp1 is not None

            # Changing embedding dimensions triggers namespace_reset_notice=True
            updated2 = await client.put(
                "/api/v1/system/cache/config",
                headers=admin_headers,
                json={
                    "expected_revision": u1["revision"],
                    "config": {**u1["config"], "embedding_dimensions": 256},
                    "clear_qdrant_api_key": True,
                },
            )
            assert updated2.status_code == 200, updated2.text
            u2 = updated2.json()
            assert u2["namespace_reset_notice"] is True
            assert u2["embedding_fingerprint"] != fp1
            assert u2["secrets"]["qdrant_configured"] is False

            # 3) Test connection probes (SQLite vector store + SystemOne mock classifier)
            probe_vec = await client.post(
                "/api/v1/system/cache/test-connection",
                headers=admin_headers,
                json={"target": "vector_store", "backend": "sqlite"},
            )
            assert probe_vec.status_code == 200
            assert probe_vec.json()["ok"] is True

            probe_clf = await client.post(
                "/api/v1/system/cache/test-connection",
                headers=admin_headers,
                json={"target": "classifier", "classifier_backend": "systemone_mock"},
            )
            assert probe_clf.status_code == 200
            assert probe_clf.json()["ok"] is True

            # 4) Interactive SystemOne mock classifier endpoint
            cls_rt = await client.post(
                "/api/v1/system/cache/systemone/classify",
                headers=member_headers,
                json={"query": "bitcoin price right now"},
            )
            assert cls_rt.status_code == 200
            assert cls_rt.json()["category"] == "realtime"
            assert cls_rt.json()["source"] == "systemone_mock"

            cls_eg = await client.post(
                "/api/v1/system/cache/systemone/classify",
                headers=member_headers,
                json={"query": "what is reciprocal rank fusion algorithm"},
            )
            assert cls_eg.status_code == 200
            assert cls_eg.json()["category"] == "evergreen"

            # 5) Populate a search entry, inspect entries, pin/unpin, delete, and system metrics
            s1 = await client.post(
                "/search",
                headers=admin_headers,
                json={
                    "query": "what is reciprocal rank fusion",
                    "limit": 3,
                    "project_id": str(pid),
                    "routing": {"mode": "require", "providers": ["exa"]},
                },
            )
            assert s1.status_code == 200
            await drain_background_tasks()
            await asyncio.sleep(0.05)

            entries = (
                await client.get(f"/api/v1/projects/{pid}/cache/entries", headers=member_headers)
            ).json()
            assert entries["total"] == 1
            entry_id = entries["items"][0]["entry_id"]
            assert entries["items"][0]["pinned"] is False

            # Member cannot pin (403); admin pins -> survives purge!
            assert (
                await client.patch(
                    f"/api/v1/projects/{pid}/cache/entries/{entry_id}",
                    headers=member_headers,
                    json={"pinned": True},
                )
            ).status_code == 403
            pin_ok = await client.patch(
                f"/api/v1/projects/{pid}/cache/entries/{entry_id}",
                headers=admin_headers,
                json={"pinned": True},
            )
            assert pin_ok.status_code == 200 and pin_ok.json()["pinned"] is True

            # System metrics & cleanup endpoints (admin only)
            assert (
                await client.get("/api/v1/system/cache/metrics", headers=member_headers)
            ).status_code == 403
            sys_m = await client.get("/api/v1/system/cache/metrics", headers=admin_headers)
            assert sys_m.status_code == 200 and sys_m.json()["storage_entries"] >= 1
            sys_c = await client.post("/api/v1/system/cache/cleanup", headers=admin_headers)
            assert sys_c.status_code == 200

            # Single-entry delete removes the pinned entry explicitly
            del_ok = await client.delete(
                f"/api/v1/projects/{pid}/cache/entries/{entry_id}", headers=admin_headers
            )
            assert del_ok.status_code == 200 and del_ok.json()["deleted"] is True
            after = (
                await client.get(f"/api/v1/projects/{pid}/cache/entries", headers=member_headers)
            ).json()
            assert after["total"] == 0
    finally:
        await drain_background_tasks()
        clear_config_cache()
        clear_quota_poll_cache()
        await repository.close()
