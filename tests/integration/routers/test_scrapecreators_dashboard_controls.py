"""Integration tests for ScrapeCreators team mapping, key status, and admin controls."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from polyweb.configuration.config import get_settings
from polyweb.infrastructure.secrets import PROVIDER_ENV_VARS
from polyweb.models.contracts import HealthStatus, ProviderHealth
from polyweb.persistence.audit import SystemAuditEventRow
from polyweb.persistence.projects import ProjectMembershipRow
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.pools import POOL_LINK_DELETED
from tests.encrypted_secrets_helpers import assert_no_sentinels
from tests.fixtures.auth import (
    account_id_from_pair,
    bare_login,
    raw_auth_headers,
    register_system_admin_login,
    temp_email,
)
from tests.fixtures.execution import add_execution_member, seed_execution_project
from tests.integration.services.oauth.oauth_stubs import install_http_stub

_PASSPHRASE = "scrapecreators-dashboard-passphrase-10"
_PRIMARY_SECRET = "sc_test_team_primary_secret_0001"
_CAPPED_SECRET = "sc_test_team_capped_secret_0002"
_ROTATED_SECRET = "sc_test_team_rotated_secret_0003"
_INVALID_SECRET = "sc_test_team_invalid_secret_0004"


class _TeamScrapeCreatorsWire:
    """Offline wire double simulating shared team credits, per-key 402, stale 503, and top-up."""

    def __init__(self) -> None:
        self.team_credits = 25000
        self.balance_status = 200
        self.capped_key_secret = _CAPPED_SECRET
        self.invalid_key_secrets: set[str] = set()
        self.balance_calls = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "api.scrapecreators.com":
            return httpx.Response(404, json={"error": "unexpected_host"})
        if request.url.path == "/v1/account/credit-balance":
            self.balance_calls += 1
            if request.headers.get("x-api-key") in self.invalid_key_secrets:
                return httpx.Response(401, json={"error": "Invalid API key"})
            if self.balance_status != 200:
                return httpx.Response(self.balance_status, json={"error": "service_unavailable"})
            return httpx.Response(
                200,
                headers={"content-type": "text/plain; charset=utf-8"},
                text=f'{{"creditCount": {self.team_credits}}}',
            )
        if request.url.path == "/v1/google/search":
            if request.headers.get("x-api-key") == self.capped_key_secret:
                return httpx.Response(
                    402,
                    json={
                        "success": False,
                        "credits_charged": 0,
                        "credits_remaining": 0,
                        "error": "api_key_credit_limit_exceeded",
                    },
                )
            self.team_credits = max(0, self.team_credits - 1)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": self.team_credits,
                    "results": [
                        {
                            "title": "Team Result",
                            "url": "https://example.com/team-result",
                            "description": "Synthetic team result",
                        }
                    ],
                },
            )
        return httpx.Response(404, json={"error": "not_found"})


@pytest.fixture
def hermetic_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", _PASSPHRASE)
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / ".secret_key"))
    for var in PROVIDER_ENV_VARS.values():
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    get_settings.cache_clear()
    try:
        yield tmp_path
    finally:
        get_settings.cache_clear()


@pytest_asyncio.fixture
async def repository(tmp_path: Path):
    repo = await SQLiteRepository.open(tmp_path / "sc-dashboard.db")
    try:
        yield repo
    finally:
        await repo.close()


def _create_key(client: TestClient, headers: dict[str, str], label: str, secret: str) -> str:
    resp = client.post(
        "/api/v1/account/vault/keys",
        headers=headers,
        json={"provider_type": "scrapecreators", "label": label, "secret": secret},
    )
    assert resp.status_code == 201, resp.text
    assert_no_sentinels(resp.text, (secret,), f"create key {label}")
    return str(resp.json()["id"])


@pytest.mark.asyncio
async def test_team_mapping_shared_balance_key_status_stale_and_topup(
    hermetic_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    import polyweb.routers.limits as limits_router

    wire = _TeamScrapeCreatorsWire()
    install_http_stub(monkeypatch, wire)
    app = create_app(None, repository=repository)

    now = datetime(2026, 9, 6, 10, 0, tzinfo=UTC)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(limits_router, "datetime", _Clock)

    with TestClient(app) as client:
        admin = await register_system_admin_login(client, repository, temp_email("sc-admin"))
        admin_headers = raw_auth_headers(admin["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(admin))
        pid = str(project.project_id)

        member = await bare_login(client, repository, temp_email("sc-member"))
        await add_execution_member(
            repository,
            project_id=project.project_id,
            user_id=account_id_from_pair(member),
            granted_by=account_id_from_pair(admin),
        )
        member_headers = raw_auth_headers(member["access_token"])

        # Enable ScrapeCreators for execution steps
        assert (
            client.patch(
                "/api/v1/providers/scrapecreators", json={"enabled": True}, headers=admin_headers
            ).status_code
            == 200
        )

        primary_id = _create_key(client, admin_headers, "SC Primary", _PRIMARY_SECRET)
        capped_id = _create_key(client, admin_headers, "SC Capped", _CAPPED_SECRET)

        # Assign project pool with local USD budget on primary key
        pool_resp = client.post(
            f"/api/v1/account/vault/keys/{primary_id}/pools",
            headers=admin_headers,
            json={
                "label": "Alpha SC",
                "project_id": pid,
                "rate": {"limit": 60, "window_seconds": 60},
                "budget": {"limit": 20.0, "period": "month"},
                "operations": ["search", "fetch"],
            },
        )
        assert pool_resp.status_code == 201, pool_resp.text

        # Non-admin member cannot read or mutate team mappings
        assert client.get("/api/v1/account/vault/teams", headers=member_headers).status_code == 403
        assert (
            client.post(
                "/api/v1/account/vault/teams",
                headers=member_headers,
                json={
                    "provider_type": "scrapecreators",
                    "pool_key": "sc-team-alpha",
                    "label": "Team Alpha",
                },
            ).status_code
            == 403
        )
        assert (
            client.put(
                f"/api/v1/account/vault/keys/{primary_id}/team",
                headers=member_headers,
                json={"team_pool_id": "00000000-0000-4000-8000-000000000001"},
            ).status_code
            == 403
        )

        # Admin creates explicit team and maps both keys to it
        team_resp = client.post(
            "/api/v1/account/vault/teams",
            headers=admin_headers,
            json={
                "provider_type": "scrapecreators",
                "pool_key": "sc-team-alpha",
                "label": "Team Alpha",
            },
        )
        assert team_resp.status_code == 201, team_resp.text
        team_id = team_resp.json()["id"]

        listed = client.get(
            "/api/v1/account/vault/teams",
            params={"provider_type": "scrapecreators"},
            headers=admin_headers,
        )
        assert listed.status_code == 200
        assert [t["label"] for t in listed.json()] == ["Team Alpha"]

        for kid in (primary_id, capped_id):
            link = client.put(
                f"/api/v1/account/vault/keys/{kid}/team",
                headers=admin_headers,
                json={"team_pool_id": team_id},
            )
            assert link.status_code == 200, link.text
            assert link.json()["team_pool_id"] == team_id
            assert link.json()["team_pool_label"] == "Team Alpha"

        # Before first sync: balance is unknown (null), not exhausted
        before_sync = client.get(
            "/api/v1/providers/scrapecreators/limits/keys", headers=admin_headers
        )
        assert before_sync.status_code == 200, before_sync.text
        by_id = {row["key_id"]: row for row in before_sync.json()}
        assert by_id[primary_id]["balance"] is None
        assert by_id[primary_id]["key_status"] == "active"
        assert by_id[primary_id]["team_pool_label"] == "Team Alpha"
        assert len(by_id[primary_id]["allocations"]) == 1
        assert Decimal(by_id[primary_id]["allocations"][0]["budget_limit_usd"]) == Decimal("20")
        assert Decimal(by_id[primary_id]["allocations"][0]["budget_remaining_usd"]) == Decimal("20")

        # Sync primary key -> BOTH team keys share one team balance (25000)
        sync_resp = client.post(
            f"/api/v1/providers/scrapecreators/limits/keys/{primary_id}/sync",
            headers=admin_headers,
        )
        assert sync_resp.status_code == 200, sync_resp.text
        after_sync = client.get(
            "/api/v1/providers/scrapecreators/limits/keys", headers=admin_headers
        )
        assert after_sync.status_code == 200
        assert "crd" not in after_sync.text.lower()
        assert_no_sentinels(
            after_sync.text, (_PRIMARY_SECRET, _CAPPED_SECRET, _ROTATED_SECRET), "limits/keys"
        )
        by_id = {row["key_id"]: row for row in after_sync.json()}
        for kid in (primary_id, capped_id):
            assert Decimal(by_id[kid]["balance"]["remaining"]) == Decimal("25000")
            assert by_id[kid]["balance"]["stale"] is False
            assert by_id[kid]["key_status"] == "active"

        # Bind capped key to a second project and trigger its per-key 402
        proj2 = await seed_execution_project(
            repository, user_id=account_id_from_pair(admin), slug="beta-capped", name="Beta Capped"
        )
        pool2 = client.post(
            f"/api/v1/account/vault/keys/{capped_id}/pools",
            headers=admin_headers,
            json={
                "label": "Beta SC",
                "project_id": str(proj2.project_id),
                "rate": {"limit": 60, "window_seconds": 60},
                "operations": ["search", "fetch"],
            },
        )
        assert pool2.status_code == 201, pool2.text
        capped_402 = client.post(
            "/search",
            headers=admin_headers,
            json={
                "project_id": str(proj2.project_id),
                "query": "capped probe",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert capped_402.status_code == 402, capped_402.text

        after_cap = client.get(
            "/api/v1/providers/scrapecreators/limits/keys", headers=admin_headers
        )
        by_id = {row["key_id"]: row for row in after_cap.json()}
        assert by_id[capped_id]["key_status"] == "key_limit_exceeded"
        assert by_id[primary_id]["key_status"] == "active"
        # Shared team balance was NOT zeroed by per-key 402
        assert Decimal(by_id[primary_id]["balance"]["remaining"]) == Decimal("25000")

        # Rotating capped key clears per-key exhaustion status
        rot = client.post(
            f"/api/v1/account/vault/keys/{capped_id}/rotate",
            headers=admin_headers,
            json={"expected_generation": 1, "secret": _ROTATED_SECRET},
        )
        assert rot.status_code == 200, rot.text
        after_rot = client.get(
            "/api/v1/providers/scrapecreators/limits/keys", headers=admin_headers
        )
        by_id = {row["key_id"]: row for row in after_rot.json()}
        assert by_id[capped_id]["key_status"] == "active"

        # Failed balance refresh marks shared balance stale while keeping 25000
        now += timedelta(minutes=2)
        wire.balance_status = 503
        stale_sync = client.post(
            f"/api/v1/providers/scrapecreators/limits/keys/{primary_id}/sync",
            headers=admin_headers,
        )
        assert stale_sync.status_code == 200
        assert stale_sync.json()["status"] == "failed"
        after_stale = client.get(
            "/api/v1/providers/scrapecreators/limits/keys", headers=admin_headers
        )
        by_id = {row["key_id"]: row for row in after_stale.json()}
        assert by_id[primary_id]["balance"]["stale"] is True
        assert Decimal(by_id[primary_id]["balance"]["remaining"]) == Decimal("25000")

        # Top-up + recovery clears stale and reflects new 30000 credit balance
        now += timedelta(minutes=2)
        wire.balance_status = 200
        wire.team_credits = 30000
        topup_sync = client.post(
            f"/api/v1/providers/scrapecreators/limits/keys/{primary_id}/sync",
            headers=admin_headers,
        )
        assert topup_sync.status_code == 200
        assert topup_sync.json()["status"] == "synced"
        after_topup = client.get(
            "/api/v1/providers/scrapecreators/limits/keys", headers=admin_headers
        )
        by_id = {row["key_id"]: row for row in after_topup.json()}
        assert by_id[primary_id]["balance"]["stale"] is False
        assert Decimal(by_id[primary_id]["balance"]["remaining"]) == Decimal("30000")

        # Unlink clears team mapping cleanly and records POOL_LINK_DELETED audit events
        unlink = client.delete(
            f"/api/v1/account/vault/keys/{capped_id}/team", headers=admin_headers
        )
        assert unlink.status_code == 200, unlink.text
        assert unlink.json()["team_pool_id"] is None
        assert unlink.json()["team_pool_label"] is None

        async with repository.session() as session:
            audit_rows = (
                (
                    await session.execute(
                        select(SystemAuditEventRow).where(
                            SystemAuditEventRow.action == POOL_LINK_DELETED,
                            SystemAuditEventRow.target_id.like(f"{team_id}:{capped_id}:%"),
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(audit_rows) == 2


@pytest.mark.asyncio
async def test_team_validation_duplicates_sibling_fallback_rotation_and_project_masking(
    hermetic_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    import polyweb.routers.limits as limits_router

    wire = _TeamScrapeCreatorsWire()
    wire.invalid_key_secrets.add(_INVALID_SECRET)
    install_http_stub(monkeypatch, wire)
    app = create_app(None, repository=repository)

    now = datetime(2026, 9, 6, 12, 0, tzinfo=UTC)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(limits_router, "datetime", _Clock)

    with TestClient(app) as client:
        admin = await register_system_admin_login(client, repository, temp_email("sc-r1-admin"))
        admin_headers = raw_auth_headers(admin["access_token"])

        # Blank, control-character, and reserved-prefix team payloads return 422 (never 500)
        for bad_payload in (
            {"provider_type": "scrapecreators", "label": "   "},
            {"provider_type": "scrapecreators", "label": "Valid Team", "pool_key": "   "},
            {"provider_type": "scrapecreators", "label": "Team\nBad"},
            {"provider_type": "scrapecreators", "label": "Valid Team", "pool_key": "sc\tbad"},
            {"provider_type": "scrapecreators", "label": "Valid Team", "pool_key": "vault-key:x"},
        ):
            bad = client.post(
                "/api/v1/account/vault/teams", headers=admin_headers, json=bad_payload
            )
            assert bad.status_code == 422, (bad_payload, bad.status_code, bad.text)

        # Case-insensitive duplicate team labels return 409 Conflict
        created = client.post(
            "/api/v1/account/vault/teams",
            headers=admin_headers,
            json={"provider_type": "scrapecreators", "label": "Team Alpha"},
        )
        assert created.status_code == 201, created.text
        team_id = created.json()["id"]

        dup = client.post(
            "/api/v1/account/vault/teams",
            headers=admin_headers,
            json={"provider_type": "scrapecreators", "label": "  team alpha  "},
        )
        assert dup.status_code == 409, dup.text

        # Syncing a bad team key falls back to its healthy owned sibling on the same team
        bad_id = _create_key(client, admin_headers, "SC Bad", _INVALID_SECRET)
        healthy_id = _create_key(client, admin_headers, "SC Healthy", _PRIMARY_SECRET)
        for kid in (bad_id, healthy_id):
            link = client.put(
                f"/api/v1/account/vault/keys/{kid}/team",
                headers=admin_headers,
                json={"team_pool_id": team_id},
            )
            assert link.status_code == 200, link.text

        wire.team_credits = 18500
        fallback_sync = client.post(
            f"/api/v1/providers/scrapecreators/limits/keys/{bad_id}/sync",
            headers=admin_headers,
        )
        assert fallback_sync.status_code == 200, fallback_sync.text
        assert fallback_sync.json()["status"] == "synced"

        usage = client.get("/api/v1/providers/scrapecreators/limits/keys", headers=admin_headers)
        by_id = {row["key_id"]: row for row in usage.json()}
        assert Decimal(by_id[bad_id]["balance"]["remaining"]) == Decimal("18500")
        assert Decimal(by_id[healthy_id]["balance"]["remaining"]) == Decimal("18500")
        assert by_id[bad_id]["balance"]["stale"] is False

        # Rotating a key with prior 401 health clears auth_error back to active
        await repository.record_health(
            ProviderHealth(
                provider="scrapecreators",
                status=HealthStatus.UNAVAILABLE,
                checked_at=datetime.now(UTC) - timedelta(seconds=5),
                message="401 unauthorized: invalid api key",
            ),
            credential_id=UUID(bad_id),
        )
        before_rot = client.get(
            "/api/v1/providers/scrapecreators/limits/keys", headers=admin_headers
        )
        by_id = {row["key_id"]: row for row in before_rot.json()}
        assert by_id[bad_id]["key_status"] == "auth_error"

        rot = client.post(
            f"/api/v1/account/vault/keys/{bad_id}/rotate",
            headers=admin_headers,
            json={"expected_generation": 1, "secret": _ROTATED_SECRET},
        )
        assert rot.status_code == 200, rot.text
        after_rot = client.get(
            "/api/v1/providers/scrapecreators/limits/keys", headers=admin_headers
        )
        by_id = {row["key_id"]: row for row in after_rot.json()}
        assert by_id[bad_id]["key_status"] == "active"

        # Non-system project admin sees "Unavailable project" for projects they lose access to
        proj_admin = await bare_login(client, repository, temp_email("sc-proj-admin"))
        proj_admin_id = account_id_from_pair(proj_admin)
        proj_admin_headers = raw_auth_headers(proj_admin["access_token"])
        visible_proj = await seed_execution_project(
            repository, user_id=proj_admin_id, slug="visible-sc", name="Visible SC"
        )
        hidden_proj = await seed_execution_project(
            repository, user_id=proj_admin_id, slug="secret-sc", name="Secret SC"
        )
        owned_key = _create_key(client, proj_admin_headers, "PA Key", _PRIMARY_SECRET)
        for proj, label in ((visible_proj, "Vis Pool"), (hidden_proj, "Hid Pool")):
            resp = client.post(
                f"/api/v1/account/vault/keys/{owned_key}/pools",
                headers=proj_admin_headers,
                json={
                    "label": label,
                    "project_id": str(proj.project_id),
                    "rate": {"limit": 30, "window_seconds": 60},
                    "operations": ["search", "fetch"],
                },
            )
            assert resp.status_code == 201, resp.text

        async with repository.session() as session:
            await session.execute(
                update(ProjectMembershipRow)
                .where(
                    ProjectMembershipRow.project_id == str(hidden_proj.project_id),
                    ProjectMembershipRow.user_id == str(proj_admin_id),
                )
                .values(status="suspended")
            )
            await session.commit()

        pa_usage = client.get(
            "/api/v1/providers/scrapecreators/limits/keys", headers=proj_admin_headers
        )
        assert pa_usage.status_code == 200, pa_usage.text
        assert "Secret SC" not in pa_usage.text
        alloc_names = [a["project_name"] for a in pa_usage.json()[0]["allocations"]]
        assert sorted(alloc_names) == ["Unavailable project", "Visible SC"]


@pytest.mark.asyncio
async def test_scrapecreators_project_controls_server_enforcement_and_persistence(
    hermetic_env: Path,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    app = create_app(None, repository=repository)

    with TestClient(app) as client:
        admin = await register_system_admin_login(client, repository, temp_email("sc-set-admin"))
        admin_headers = raw_auth_headers(admin["access_token"])
        project = await seed_execution_project(repository, user_id=account_id_from_pair(admin))
        pid = str(project.project_id)

        member = await bare_login(client, repository, temp_email("sc-set-member"))
        await add_execution_member(
            repository,
            project_id=project.project_id,
            user_id=account_id_from_pair(member),
            granted_by=account_id_from_pair(admin),
        )
        member_headers = raw_auth_headers(member["access_token"])

        initial = client.get(f"/api/v1/projects/{pid}/settings", headers=admin_headers)
        assert initial.status_code == 200, initial.text
        rev = initial.json()["project_revision"] or 0

        # Non-admin member cannot mutate ScrapeCreators project settings
        denied = client.put(
            f"/api/v1/projects/{pid}/settings",
            headers=member_headers,
            json={
                "expected_revision": rev,
                "execution": {"scrapecreators_max_credits_per_call": 10},
            },
        )
        assert denied.status_code == 403, denied.text

        # Invalid/unbounded combinations rejected server-side
        for bad_execution in (
            {"scrapecreators_multi_credit_enabled": True, "scrapecreators_max_credits_per_call": 1},
            {
                "scrapecreators_paid_transcript_enabled": True,
                "scrapecreators_multi_credit_enabled": False,
                "scrapecreators_max_credits_per_call": 15,
            },
            {
                "scrapecreators_paid_transcript_enabled": True,
                "scrapecreators_multi_credit_enabled": True,
                "scrapecreators_max_credits_per_call": 5,
            },
            {"scrapecreators_max_credits_per_call": 101},
        ):
            bad = client.put(
                f"/api/v1/projects/{pid}/settings",
                headers=admin_headers,
                json={"expected_revision": rev, "execution": bad_execution},
            )
            assert bad.status_code in (400, 422), (bad_execution, bad.status_code, bad.text)

        # Valid admin update persists across reload
        valid = client.put(
            f"/api/v1/projects/{pid}/settings",
            headers=admin_headers,
            json={
                "expected_revision": rev,
                "execution": {
                    "scrapecreators_max_credits_per_call": 15,
                    "scrapecreators_multi_credit_enabled": True,
                    "scrapecreators_paid_transcript_enabled": True,
                    "scrapecreators_upstream_cache_enabled": False,
                    "scrapecreators_fetch_cache_ttl_seconds": 3600,
                },
            },
        )
        assert valid.status_code == 200, valid.text

        reloaded = client.get(f"/api/v1/projects/{pid}/settings", headers=admin_headers)
        assert reloaded.status_code == 200
        fields = reloaded.json()["fields"]
        assert fields["execution.scrapecreators_max_credits_per_call"]["effective_value"] == 15
        assert fields["execution.scrapecreators_multi_credit_enabled"]["effective_value"] is True
        assert fields["execution.scrapecreators_paid_transcript_enabled"]["effective_value"] is True
        assert fields["execution.scrapecreators_upstream_cache_enabled"]["effective_value"] is False
        assert fields["execution.scrapecreators_fetch_cache_ttl_seconds"]["effective_value"] == 3600
