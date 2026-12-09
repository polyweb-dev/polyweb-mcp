"""Integration tests for build identity, MCP /health, system-updates RBAC, and updater daemon."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from polyweb.cli.updater import build_updater_app
from polyweb.configuration.config import get_settings
from polyweb.infrastructure.updater_client import sign_updater_request
from polyweb.mcp.auth import build_http_app
from polyweb.mcp.server import create_server
from polyweb.models.release import (
    ChannelIndex,
    InstalledState,
    ReleaseDocsLinks,
    ReleaseImages,
    ReleaseManifest,
    ReleaseVerification,
    UpgradeMetadata,
)
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from polyweb.services.release_updater import ReleaseUpdater
from polyweb.services.users import AuthService
from tests.fixtures.auth import TEMP_PASSWORD, create_temp_user
from tests.unit.services.test_release_updater import FakeRuntimeBackend

_SECRET = "test-updater-hmac-secret-32-bytes-minimum!!"


def _catalog() -> tuple[InstalledState, ChannelIndex]:
    img_b0 = "ghcr.io/polyweb-dev/polyweb-backend@sha256:" + ("0" * 64)
    img_u0 = "ghcr.io/polyweb-dev/polyweb-ui@sha256:" + ("1" * 64)
    img_b1 = "ghcr.io/polyweb-dev/polyweb-backend@sha256:" + ("2" * 64)
    img_u1 = "ghcr.io/polyweb-dev/polyweb-ui@sha256:" + ("3" * 64)
    r0 = ReleaseManifest(
        version="0.1.0",
        channel="beta",
        git_sha="a" * 40,
        built_at="2026-12-08T00:00:00Z",
        alembic_revision="0009_usage_event_cost",
        images=ReleaseImages(backend=img_b0, ui=img_u0),
        upgrade=UpgradeMetadata(min_supported_source="0.1.0"),
        docs=ReleaseDocsLinks(
            guide_url="https://docs.polyweb.dev/beta/",
            release_notes_url="https://docs.polyweb.dev/releases/v0-1-0/",
        ),
        verification=ReleaseVerification(smoke_passed_at="2026-12-08T00:01:00Z"),
    )
    r1 = ReleaseManifest(
        version="0.1.1",
        channel="beta",
        git_sha="b" * 40,
        built_at="2026-12-08T01:00:00Z",
        alembic_revision="0010_next",
        images=ReleaseImages(backend=img_b1, ui=img_u1),
        upgrade=UpgradeMetadata(min_supported_source="0.1.0"),
        docs=ReleaseDocsLinks(
            guide_url="https://docs.polyweb.dev/beta/",
            release_notes_url="https://docs.polyweb.dev/releases/v0-1-1/",
        ),
        verification=ReleaseVerification(smoke_passed_at="2026-12-08T01:01:00Z"),
    )
    installed = InstalledState(
        version="0.1.0",
        channel="beta",
        backend_digest=img_b0,
        ui_digest=img_u0,
        alembic_revision="0009_usage_event_cost",
    )
    catalog = ChannelIndex(
        generated_at="2026-12-08T01:05:00Z",
        channels={"stable": None, "beta": "0.1.1", "nightly": None},
        releases={"0.1.0": r0, "0.1.1": r1},
    )
    return installed, catalog


async def test_api_health_ready_and_system_updates_rbac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLYWEB_AUTH_JWT_SECRET", "s" * 40)
    get_settings.cache_clear()
    db_path = tmp_path / "api.db"

    async with await SQLiteRepository.open(db_path) as repo:
        app = create_app(repository=repo)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as pre_client:
            # Before lifespan runs, /health/ready reports 503 not_ready
            pre_ready = await pre_client.get("/health/ready")
            assert pre_ready.status_code == 503
            assert pre_ready.json()["status"] == "not_ready"

        async with app.router.lifespan_context(app):
            await create_temp_user(repo, "admin@example.com", system_admin=True)
            await create_temp_user(repo, "member@example.com", system_admin=False)

            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                admin_login = await client.post(
                    "/auth/jwt/login",
                    data={"username": "admin@example.com", "password": TEMP_PASSWORD},
                )
                assert admin_login.status_code == 200
                admin_token = admin_login.json()["access_token"]

                member_login = await client.post(
                    "/auth/jwt/login",
                    data={"username": "member@example.com", "password": TEMP_PASSWORD},
                )
                assert member_login.status_code == 200
                member_token = member_login.json()["access_token"]
                # Public liveness and readiness
                health = await client.get("/health")
                assert health.status_code == 200
                assert health.json() == {"status": "ok"}

                ready = await client.get("/health/ready")
                assert ready.status_code == 200
                ready_body = ready.json()
                assert ready_body["status"] == "ready"
                assert ready_body["version"]
                assert ready_body["alembic_revision"]

                # Anonymous denied
                assert (await client.get("/api/v1/system/version")).status_code == 401
                assert (await client.get("/api/v1/system/updates/plan")).status_code == 401
                assert (
                    await client.post("/api/v1/system/updates", json={"target_version": "0.1.1"})
                ).status_code == 401

                # Non-admin can read build version (for Help link), denied on updates
                ver_resp = await client.get(
                    "/api/v1/system/version", headers={"Authorization": f"Bearer {member_token}"}
                )
                assert ver_resp.status_code == 200
                assert ver_resp.json()["docs_url"].startswith("https://docs.polyweb.dev/")

                assert (
                    await client.get(
                        "/api/v1/system/updates/plan",
                        headers={"Authorization": f"Bearer {member_token}"},
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        "/api/v1/system/updates",
                        json={"target_version": "0.1.1"},
                        headers={"Authorization": f"Bearer {member_token}"},
                    )
                ).status_code == 403

                # System admin succeeds (updater unconfigured reports graceful status)
                plan_resp = await client.get(
                    "/api/v1/system/updates/plan",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                assert plan_resp.status_code == 200
                assert plan_resp.json()["updater_configured"] is False

                # Configured updater: POST /api/v1/system/updates signs HMAC & forwards cleanly
                installed, catalog = _catalog()
                updater = ReleaseUpdater(FakeRuntimeBackend(installed), tmp_path / "wired-updater")
                updater_app = build_updater_app(
                    updater, hmac_secret=_SECRET, load_catalog=lambda: catalog, run_async=False
                )
                monkeypatch.setenv("POLYWEB_UPDATER_URL", "http://updater")
                monkeypatch.setenv("POLYWEB_UPDATER_HMAC_SECRET", _SECRET)
                get_settings.cache_clear()
                monkeypatch.setattr(
                    "polyweb.infrastructure.updater_client._build_client",
                    lambda _url, _timeout: (
                        httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=updater_app),
                            base_url="http://updater",
                        ),
                        "",
                    ),
                )
                wired_plan = await client.get(
                    "/api/v1/system/updates/plan",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                assert wired_plan.status_code == 200
                assert wired_plan.json()["updater_configured"] is True
                assert wired_plan.json()["available_version"] == "0.1.1"

                started = await client.post(
                    "/api/v1/system/updates",
                    json={
                        "target_version": "0.1.1",
                        "channel": "beta",
                        "idempotency_key": "api-start-1",
                    },
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                assert started.status_code == 202
                started_body = started.json()
                assert started_body["status"] == "completed"
                assert started_body["progress_token"]
                assert started_body["progress_url"].startswith("/_updater/jobs/")

        # After lifespan teardown, /health/ready returns 503 not_ready again
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as post_client:
            post_ready = await post_client.get("/health/ready")
            assert post_ready.status_code == 503
            assert post_ready.json()["status"] == "not_ready"
    get_settings.cache_clear()


async def test_api_health_ready_returns_503_when_repo_missing_or_db_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLYWEB_AUTH_JWT_SECRET", "s" * 40)
    get_settings.cache_clear()

    # App with no repository (injected adapters=[]) must report 503 not_ready
    no_repo_app = create_app(adapters=[])
    async with (
        no_repo_app.router.lifespan_context(no_repo_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=no_repo_app), base_url="http://test"
        ) as client,
    ):
        resp = await client.get("/health/ready")
        assert resp.status_code == 503
        assert resp.json()["status"] == "not_ready"

    # App with real repository maps SQLite errors and revision drift to 503 degraded (never 500)
    db_path = tmp_path / "ready-fail.db"
    async with await SQLiteRepository.open(db_path) as repo:
        app = create_app(repository=repo)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):

            def _raise_locked(_path: Path, *, timeout: float = 1.0) -> str | None:
                del timeout
                raise sqlite3.OperationalError("database is locked")

            monkeypatch.setattr("polyweb.routers.api.read_database_revision", _raise_locked)
            err_resp = await client.get("/health/ready")
            assert err_resp.status_code == 503
            assert err_resp.json()["status"] == "degraded"
            assert err_resp.json()["alembic_revision"] == "unversioned"

            monkeypatch.setattr(
                "polyweb.routers.api.read_database_revision",
                lambda _path, *, timeout=1.0: "0001_alpha_baseline",
            )
            drift_resp = await client.get("/health/ready")
            assert drift_resp.status_code == 503
            assert drift_resp.json()["status"] == "degraded"
            assert drift_resp.json()["alembic_revision"] == "0001_alpha_baseline"
    get_settings.cache_clear()


async def test_updater_http_daemon_enforces_hmac_and_progress_token(tmp_path: Path) -> None:
    installed, catalog = _catalog()
    backend = FakeRuntimeBackend(installed)
    updater = ReleaseUpdater(backend, tmp_path / "updater-state")
    app = build_updater_app(
        updater,
        hmac_secret=_SECRET,
        load_catalog=lambda: catalog,
        run_async=False,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://updater") as client:
        assert (await client.get("/_updater/health")).status_code == 200

        # Unsigned internal request rejected
        assert (await client.post("/_updater/internal/plan", content=b"{}")).status_code == 401

        # Stale timestamp rejected
        stale_headers = sign_updater_request(
            secret=_SECRET,
            method="POST",
            path="/_updater/internal/plan",
            actor="admin-1",
            body=b"{}",
            timestamp=int(time.time()) - 3600,
        )
        assert (
            await client.post("/_updater/internal/plan", content=b"{}", headers=stale_headers)
        ).status_code == 401

        # Signed start request succeeds and returns job-scoped progress token
        start_body = json.dumps(
            {"target_version": "0.1.1", "channel": "beta", "idempotency_key": "http-idem-1"}
        ).encode("utf-8")
        start_headers = sign_updater_request(
            secret=_SECRET,
            method="POST",
            path="/_updater/internal/jobs",
            actor="admin-1",
            body=start_body,
        )
        started = await client.post(
            "/_updater/internal/jobs", content=start_body, headers=start_headers
        )
        assert started.status_code == 202
        data: dict[str, Any] = started.json()
        job_id = data["job_id"]
        token = data["progress_token"]

        # Exact wire replay of the same signed headers/nonce is rejected with 401
        wire_replay = await client.post(
            "/_updater/internal/jobs", content=start_body, headers=start_headers
        )
        assert wire_replay.status_code == 401

        # Freshly signed idempotent retry returns existing job without rotating token
        retry_headers = sign_updater_request(
            secret=_SECRET,
            method="POST",
            path="/_updater/internal/jobs",
            actor="admin-1",
            body=start_body,
        )
        replay = await client.post(
            "/_updater/internal/jobs", content=start_body, headers=retry_headers
        )
        assert replay.status_code == 202
        assert replay.json()["job_id"] == job_id
        assert replay.json()["progress_token"] is None

        # Malformed JSON / invalid request payload returns 400/422 instead of 500
        bad_plan_headers = sign_updater_request(
            secret=_SECRET,
            method="POST",
            path="/_updater/internal/plan",
            actor="admin-1",
            body=b"{not-json",
        )
        assert (
            await client.post(
                "/_updater/internal/plan", content=b"{not-json", headers=bad_plan_headers
            )
        ).status_code == 400

        bad_job_headers = sign_updater_request(
            secret=_SECRET,
            method="POST",
            path="/_updater/internal/jobs",
            actor="admin-1",
            body=b'{"channel":"invalid-channel"}',
        )
        assert (
            await client.post(
                "/_updater/internal/jobs",
                content=b'{"channel":"invalid-channel"}',
                headers=bad_job_headers,
            )
        ).status_code == 422

        # Progress endpoint rejects missing or wrong token and sets hardened headers
        unauth_prog = await client.get(f"/_updater/jobs/{job_id}")
        assert unauth_prog.status_code == 401
        assert unauth_prog.headers["cache-control"] == "no-store"
        assert unauth_prog.headers["referrer-policy"] == "no-referrer"
        assert (
            await client.get(
                f"/_updater/jobs/{job_id}", headers={"Authorization": "Bearer wrong-token"}
            )
        ).status_code == 401

        # Valid token returns JSON and HTML progress independently of API
        json_prog = await client.get(
            f"/_updater/jobs/{job_id}?format=json",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert json_prog.status_code == 200
        assert json_prog.headers["cache-control"] == "no-store"
        assert json_prog.headers["referrer-policy"] == "no-referrer"
        assert json_prog.json()["status"] == "completed"

        html_prog = await client.get(
            f"/_updater/jobs/{job_id}?token={token}",
            headers={"Accept": "text/html"},
        )
        assert html_prog.status_code == 200
        assert html_prog.headers["cache-control"] == "no-store"
        assert html_prog.headers["referrer-policy"] == "no-referrer"
        assert "completed" in html_prog.text
        assert "width=device-width, initial-scale=1" in html_prog.text
        assert "color-scheme:dark" in html_prog.text
        assert "<pre>" in html_prog.text
        assert "white-space:pre-wrap" in html_prog.text
        assert "<ul>" not in html_prog.text


async def test_mcp_http_health_endpoint_is_public_and_readiness_gated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLYWEB_AUTH_JWT_SECRET", "s" * 40)
    get_settings.cache_clear()
    settings = get_settings()
    db_path = tmp_path / "mcp.db"

    auth_service = AuthService(settings, database=db_path)
    server = create_server([], database=db_path, auth_service=auth_service)
    http_app = build_http_app(server, auth_service=auth_service, settings=settings)

    transport = httpx.ASGITransport(app=http_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://mcp") as client:
        # Before lifespan runs, /health reports 503 starting (prevents rollout 502s)
        pre = await client.get("/health")
        assert pre.status_code == 503
        assert pre.json()["status"] == "starting"

        async with http_app.router.lifespan_context(http_app):
            live = await client.get("/health")
            assert live.status_code == 200
            body = live.json()
            assert body["status"] == "ok"
            assert body["version"]
    get_settings.cache_clear()
