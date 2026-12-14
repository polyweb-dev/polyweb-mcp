"""Integration tests for caller-authorized GET /budget and GET /providers/health."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest

from polyweb.adapters.youcom import YoucomAdapter
from polyweb.configuration.config import get_settings
from polyweb.infrastructure.resilience import ResilientRunner
from polyweb.models.contracts import (
    HealthStatus,
    ProviderHealth,
    QuotaSnapshot,
    QuotaSource,
    UnitKind,
)
from polyweb.models.credentials import CredentialOperation
from polyweb.models.projects import ProjectMemberAdd
from polyweb.models.provider_limits import AuthMode, LimitOperation
from polyweb.persistence.pools import UpstreamPoolRepository
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services import execution as execution_mod
from polyweb.services.pool_budget import reserve
from polyweb.services.projects import ProjectService
from tests.fixtures.api_keys import expire_key, key_for_account
from tests.fixtures.auth import (
    TEMP_PASSWORD,
    grant_system_admin,
    raw_auth_headers,
    temp_email,
    temp_principal,
)
from tests.fixtures.execution import seed_execution_project


@asynccontextmanager
async def _env(
    tmp_path, monkeypatch
) -> AsyncIterator[tuple[Any, SQLiteRepository, httpx.AsyncClient]]:
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", "caller-status-test-key")
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / "vault-key"))
    get_settings.cache_clear()
    repo = await SQLiteRepository.open(tmp_path / "caller-status.db")
    try:
        app = create_app([], repository=repo)
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                yield app, repo, client
    finally:
        await repo.close()
        get_settings.cache_clear()


async def _user(
    client: httpx.AsyncClient, repo: SQLiteRepository, prefix: str, *, admin: bool = False
) -> tuple[UUID, dict[str, str]]:
    email = temp_email(prefix)
    reg = await client.post(
        "/auth/register",
        json={
            "email": email,
            "password": TEMP_PASSWORD,
            "username": f"{prefix}-u",
            "first_name": "T",
            "last_name": "U",
        },
    )
    assert reg.status_code == 201, reg.text
    uid = UUID(reg.json()["id"])
    if admin:
        await grant_system_admin(repo, uid)
    login = await client.post(
        "/auth/jwt/login", data={"username": email, "password": TEMP_PASSWORD}
    )
    assert login.status_code == 200, login.text
    return uid, raw_auth_headers(login.json()["access_token"])


async def _add_pool(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    project_id: UUID,
    provider: str,
    label: str,
    secret: str,
    *,
    budget: dict[str, Any] | None = None,
    operations: list[str] | None = None,
) -> tuple[UUID, UUID]:
    key = await client.post(
        "/api/v1/account/vault/keys",
        headers=headers,
        json={
            "provider_type": provider,
            "label": f"{label} key",
            "secret": secret,
            "overcommit": False,
        },
    )
    assert key.status_code == 201, key.text
    cred_id = UUID(key.json()["id"])
    pool = await client.post(
        f"/api/v1/account/vault/keys/{cred_id}/pools",
        headers=headers,
        json={
            "label": label,
            "project_id": str(project_id),
            "rate": {"limit": None, "window_seconds": 60},
            "budget": budget,
            "operations": operations or ["search", "fetch"],
        },
    )
    assert pool.status_code == 201, pool.text
    return cred_id, UUID(pool.json()["id"])


async def _issue_key(
    client: httpx.AsyncClient, headers: dict[str, str], project_id: UUID, scopes: list[str]
) -> dict[str, str]:
    res = await client.post(
        f"/api/v1/projects/{project_id}/api-keys",
        headers=headers,
        json={"label": f"key-{'-'.join(scopes)}", "scopes": scopes},
    )
    assert res.status_code == 201, res.text
    return raw_auth_headers(res.json()["key"])


@pytest.mark.asyncio
async def test_caller_status_auth_rbac_and_cross_project_isolation(
    tmp_path, monkeypatch, auth_secret
):
    async with _env(tmp_path, monkeypatch) as (_, repo, client):
        for path in ("/budget", "/providers/health"):
            unauth = await client.get(path)
            assert unauth.status_code == 401
            assert "Bearer" in unauth.headers.get("www-authenticate", "")

        admin_a, hdr_a = await _user(client, repo, "admin-a", admin=True)
        member_a, hdr_mem = await _user(client, repo, "member-a")
        admin_b, hdr_b = await _user(client, repo, "admin-b", admin=True)
        _, hdr_out = await _user(client, repo, "outsider")

        proj_a = (await seed_execution_project(repo, user_id=admin_a, name="Proj A")).project_id
        proj_b = (await seed_execution_project(repo, user_id=admin_b, name="Proj B")).project_id
        async with repo.session() as session:
            from polyweb.persistence.users import UserRow

            owner_row = await session.get(UserRow, admin_a)
            assert owner_row is not None
            actor_a = temp_principal(owner_row)
        await ProjectService(repo).add_member(
            actor_a, proj_a, ProjectMemberAdd(user_id=member_a, permissions=0)
        )

        secret_a, secret_b = "secret-proj-a-never-leak", "secret-proj-b-never-leak"
        cred_a, _ = await _add_pool(
            client,
            hdr_a,
            proj_a,
            "firecrawl",
            "Alpha Pool",
            secret_a,
            budget={"limit": 10.0, "period": "month"},
        )
        cred_b, pool_b = await _add_pool(
            client,
            hdr_b,
            proj_b,
            "exa",
            "Beta Secret Pool",
            secret_b,
            budget={"limit": 99.0, "period": "day"},
        )
        await repo.record_health(
            ProviderHealth(
                provider="exa", status=HealthStatus.UNAVAILABLE, checked_at=datetime.now(UTC)
            ),
            credential_id=cred_b,
        )

        search_key_a = await _issue_key(client, hdr_a, proj_a, ["search.execute"])
        fetch_key_a = await _issue_key(client, hdr_a, proj_a, ["fetch.execute"])

        assert (await client.get("/budget", headers=hdr_mem)).status_code == 422
        assert (await client.get("/providers/health", headers=hdr_mem)).status_code == 422
        assert (
            await client.get(f"/budget?project_id={proj_b}", headers=search_key_a)
        ).status_code == 404
        assert (
            await client.get(f"/providers/health?project_id={proj_b}", headers=search_key_a)
        ).status_code == 404
        assert (
            await client.get(f"/budget?project_id={proj_a}", headers=hdr_out)
        ).status_code == 404

        for path, hdrs in [
            (f"/budget?project_id={proj_a}", hdr_mem),
            ("/budget", search_key_a),
            ("/budget", fetch_key_a),
        ]:
            resp = await client.get(path, headers=hdrs)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["project_id"] == str(proj_a)
            assert [p["provider"] for p in body["providers"]] == ["firecrawl"]
            for forbidden in (
                secret_a,
                secret_b,
                str(cred_a),
                str(cred_b),
                str(pool_b),
                "Beta Secret Pool",
            ):
                assert forbidden not in resp.text

        health_a = await client.get("/providers/health", headers=search_key_a)
        assert health_a.status_code == 200, health_a.text
        by_prov = {p["provider"]: p for p in health_a.json()["providers"]}
        assert by_prov["firecrawl"]["configured"] is True
        assert by_prov["exa"]["configured"] is False
        assert by_prov["exa"]["status"] == "unconfigured"

        revoked = await key_for_account(repo, admin_a, proj_a)
        expired = await key_for_account(repo, admin_a, proj_a)
        del_resp = await client.delete(
            f"/api/v1/projects/{proj_a}/api-keys/{revoked.api_key_id}", headers=hdr_a
        )
        assert del_resp.status_code in {200, 204}, del_resp.text
        await expire_key(repo, expired)
        for bad_hdrs in (revoked.headers(), expired.headers()):
            for path in ("/budget", "/providers/health"):
                rejected = await client.get(path, headers=bad_hdrs)
                assert rejected.status_code == 401
                assert "Bearer" in rejected.headers.get("www-authenticate", "")

        await ProjectService(repo).archive_project(actor_a, proj_a)
        assert (await client.get("/budget", headers=search_key_a)).status_code == 409
        assert (await client.get("/providers/health", headers=search_key_a)).status_code == 409


@pytest.mark.asyncio
async def test_caller_budget_caps_quotas_and_honest_nulls(tmp_path, monkeypatch, auth_secret):
    async with _env(tmp_path, monkeypatch) as (_, repo, client):
        admin_id, hdr_admin = await _user(client, repo, "bud-admin", admin=True)
        proj_id = (
            await seed_execution_project(repo, user_id=admin_id, name="Budget Proj")
        ).project_id
        api_key = await _issue_key(client, hdr_admin, proj_id, ["search.execute", "fetch.execute"])

        fc_cred, fc_pool = await _add_pool(
            client,
            hdr_admin,
            proj_id,
            "firecrawl",
            "FC Cap",
            "fc-secret",
            budget={"limit": 5.0, "period": "month"},
        )
        await _add_pool(
            client, hdr_admin, proj_id, "exa", "Exa Uncapped", "exa-secret", budget=None
        )
        _, you_pool = await _add_pool(
            client,
            hdr_admin,
            proj_id,
            "you",
            "You Exhausted",
            "you-secret",
            budget={"limit": 1.0, "period": "day"},
        )

        async with repo.session() as session:
            assert await reserve(session, fc_pool, 1_250_000)
            assert await reserve(session, you_pool, 1_000_000)
            await session.commit()

        reset_fc = datetime.now(UTC) + timedelta(days=10)
        await repo.record_quota(
            QuotaSnapshot(
                provider="firecrawl",
                unit_kind=UnitKind.CREDIT,
                limit=Decimal("500"),
                remaining=Decimal("320"),
                reset_at=reset_fc,
                source=QuotaSource.AUTHORITATIVE,
                observed_at=datetime.now(UTC),
            ),
            credential_id=fc_cred,
        )

        resp = await client.get("/budget", headers=api_key)
        assert resp.status_code == 200, resp.text
        by_prov = {p["provider"]: p for p in resp.json()["providers"]}

        fc = by_prov["firecrawl"]
        assert fc["pool_id"] == str(fc_pool) and fc["pool_label"] == "FC Cap"
        assert Decimal(str(fc["cap_usd"])) == Decimal("5")
        assert Decimal(str(fc["spent_usd"])) == Decimal("1.25")
        assert Decimal(str(fc["remaining_usd"])) == Decimal("3.75")
        assert fc["window"] == "month" and fc["reset_at"] is not None and fc["exhausted"] is False
        assert fc["provider_quota"]["unit"] == UnitKind.CREDIT.value
        assert Decimal(str(fc["provider_quota"]["allowance"])) == Decimal("500")
        assert Decimal(str(fc["provider_quota"]["remaining"])) == Decimal("320")
        assert fc["provider_quota"]["confidence"] == "authoritative"

        exa = by_prov["exa"]
        assert exa["cap_usd"] is None and exa["spent_usd"] is None and exa["remaining_usd"] is None
        assert exa["window"] is None and exa["reset_at"] is None and exa["exhausted"] is False
        assert (
            exa["provider_quota"]["remaining"] is None
            and exa["provider_quota"]["confidence"] == "unknown"
        )

        you = by_prov["you"]
        assert Decimal(str(you["remaining_usd"])) == Decimal("0")
        assert you["window"] == "day" and you["exhausted"] is True


@pytest.mark.asyncio
async def test_caller_provider_health_sustained_outage_and_exhaustion(
    tmp_path, monkeypatch, auth_secret
):
    async with _env(tmp_path, monkeypatch) as (app, repo, client):
        admin_id, hdr_admin = await _user(client, repo, "hlth-admin", admin=True)
        proj_id = (
            await seed_execution_project(repo, user_id=admin_id, name="Health Proj")
        ).project_id
        api_key = await _issue_key(client, hdr_admin, proj_id, ["search.execute", "fetch.execute"])

        _, you_pool = await _add_pool(client, hdr_admin, proj_id, "you", "You Pool", "you-secret")
        _, fc_pool = await _add_pool(
            client,
            hdr_admin,
            proj_id,
            "firecrawl",
            "FC Pool",
            "fc-secret",
            budget={"limit": 1.0, "period": "day"},
        )
        exa_cred, _ = await _add_pool(client, hdr_admin, proj_id, "exa", "Exa Pool", "exa-secret")
        tavily_cred, _ = await _add_pool(
            client,
            hdr_admin,
            proj_id,
            "tavily",
            "Tavily Pool",
            "tavily-secret",
            operations=["search"],
        )
        parallel_cred, _ = await _add_pool(
            client,
            hdr_admin,
            proj_id,
            "parallel",
            "Parallel Pool",
            "parallel-secret",
            operations=["search", "fetch"],
        )

        # Simulate sustained You.com 503 outage through YoucomAdapter + ResilientRunner.
        async def no_sleep(_seconds: float) -> None:
            return None

        failing_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _req: httpx.Response(503))
        )
        runner = ResilientRunner(
            failing_client,
            max_attempts=1,
            circuit_failure_threshold=2,
            circuit_cooldown=60.0,
            sleeper=no_sleep,
        )
        orig_factory = execution_mod.adapter_factory
        monkeypatch.setattr(
            execution_mod,
            "adapter_factory",
            lambda name: (
                (
                    lambda _c, api_key=None: YoucomAdapter(
                        failing_client, api_key=api_key, runner=runner
                    )
                )
                if name == "you"
                else orig_factory(name)
            ),
        )
        try:
            for _ in range(2):
                fail = await client.post(
                    "/search",
                    headers=api_key,
                    json={
                        "query": "outage test",
                        "routing": {
                            "mode": "require",
                            "providers": ["you"],
                            "allow_fallback": False,
                        },
                    },
                )
                assert fail.status_code >= 500, fail.text
        finally:
            await failing_client.aclose()

        # Exhaust Firecrawl pool budget locally, Exa vendor 402 quota, and Brave 429 cooldown.
        async with repo.session() as session:
            assert await reserve(session, fc_pool, 1_000_000)
            await session.commit()
        now = datetime.now(UTC)
        await app.state.limits.record_terminal_402(
            "exa", AuthMode.KEYED, credential_id=exa_cred, reset_at=now + timedelta(hours=6)
        )
        async with repo.session() as session:
            up_repo = UpstreamPoolRepository(session)
            tavily_link = await up_repo.pool_for_credential(
                credential_id=tavily_cred, operation=CredentialOperation.SEARCH
            )
            parallel_link = await up_repo.pool_for_credential(
                credential_id=parallel_cred, operation=CredentialOperation.SEARCH
            )
            assert tavily_link is not None and parallel_link is not None
        await app.state.limits.rate_limits.record_vendor_cooldown(
            "tavily",
            AuthMode.KEYED,
            45,
            now,
            credential_id=tavily_cred,
            upstream_pool_id=tavily_link.pool_id,
            operation=LimitOperation.SEARCH,
        )
        await app.state.limits.rate_limits.record_vendor_cooldown(
            "parallel",
            AuthMode.KEYED,
            40,
            now,
            credential_id=parallel_cred,
            upstream_pool_id=parallel_link.pool_id,
            operation=LimitOperation.SEARCH,
        )
        assert you_pool is not None

        resp = await client.get("/providers/health", headers=api_key)
        assert resp.status_code == 200, resp.text
        by_prov = {p["provider"]: p for p in resp.json()["providers"]}

        you = by_prov["you"]
        assert (
            you["configured"] is True
            and you["status"] == "unavailable"
            and you["routable"] is False
        )
        assert you["circuit_state"] == "open" and you["reason"] == "circuit_open"
        assert you["retry_after_seconds"] is not None and you["retry_after_seconds"] > 0
        assert you["reset_at"] is not None and you["last_error_at"] is not None

        fc = by_prov["firecrawl"]
        assert (
            fc["status"] == "exhausted"
            and fc["routable"] is False
            and fc["reason"] == "budget_exhausted"
        )
        assert fc["retry_after_seconds"] is not None and fc["reset_at"] is not None

        exa = by_prov["exa"]
        assert (
            exa["status"] == "exhausted"
            and exa["routable"] is False
            and exa["reason"] == "quota_exhausted"
        )
        assert exa["reset_at"] is not None

        tavily = by_prov["tavily"]
        assert (
            tavily["status"] == "rate_limited"
            and tavily["routable"] is False
            and tavily["reason"] == "rate_limited"
        )
        assert tavily["retry_after_seconds"] is not None and tavily["retry_after_seconds"] > 0

        parallel = by_prov["parallel"]
        assert (
            parallel["status"] == "degraded"
            and parallel["routable"] is True
            and parallel["reason"] == "partial_rate_limited"
        )
        assert parallel["retry_after_seconds"] is not None and parallel["retry_after_seconds"] > 0
        assert parallel["reset_at"] is not None

        assert (
            by_prov["serper"]["configured"] is False
            and by_prov["serper"]["status"] == "unconfigured"
        )
