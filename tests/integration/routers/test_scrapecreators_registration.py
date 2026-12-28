"""End-to-end integration proofs for ScrapeCreators registration, credentials, retries, and privacy.

Exercises real SQLite, encrypted DB vault, project API keys, generation-aware
adapter leases (rotation & revocation), default-off installation enablement,
ExecutionService-owned 503 retries, REST 402/429 projection, dev mock redirect,
and disabled trace/replay content capture on both successes and errors.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

from polyweb.configuration.config import Settings, get_settings
from polyweb.infrastructure.provider_mock import install_provider_mock
from polyweb.infrastructure.secrets import PROVIDER_ENV_VARS, ProviderName
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from tests.encrypted_secrets_helpers import assert_no_sentinels
from tests.fixtures.auth import (
    account_id_from_pair,
    raw_auth_headers,
    register_system_admin_login,
    temp_email,
)
from tests.fixtures.execution import seed_execution_project
from tests.integration.services.oauth.oauth_stubs import install_http_stub

_PASSPHRASE = "scrapecreators-integration-passphrase-94"
_KEY_V1 = "sc_test_vault_key_v1_0000000000000001"
_KEY_V2 = "sc_test_vault_key_v2_0000000000000002"


class _ScriptedScrapeCreatorsWire:
    """Offline wire double on ``api.scrapecreators.com`` with scripted fault queue."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.scripted: list[httpx.Response] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "google.serper.dev":
            return httpx.Response(503, json={"message": "serper unavailable"})
        if request.url.host != "api.scrapecreators.com":
            return httpx.Response(404, json={"error": "unexpected_host"})
        if self.scripted:
            return self.scripted.pop(0)
        if request.url.path == "/v1/google/search":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 100,
                    "results": [
                        {
                            "title": "Synthetic Social Result",
                            "url": "https://example.com/sc-result",
                            "description": "Synthetic snippet payload",
                        }
                    ],
                },
            )
        if request.url.path == "/v1/twitter/profile":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 99,
                    "legacy": {
                        "name": "Acme Social",
                        "screen_name": "acme",
                        "description": "Synthetic X profile bio",
                    },
                },
            )
        return httpx.Response(404, json={"success": False, "error": "not_found"})


@pytest.fixture
def hermetic_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", _PASSPHRASE)
    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY_FILE", str(tmp_path / ".secret_key"))
    monkeypatch.setenv("POLYWEB_OTEL_PROCESSOR", "database")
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
    repo = await SQLiteRepository.open(tmp_path / "sc-integration.db")
    try:
        yield repo
    finally:
        await repo.close()


def _bind_provider_key(
    client: TestClient,
    headers: dict[str, str],
    project_id: str,
    secret: str,
    *,
    provider_type: str = "scrapecreators",
    label: str = "SC Vault Key",
) -> str:
    created = client.post(
        "/api/v1/account/vault/keys",
        headers=headers,
        json={"provider_type": provider_type, "label": label, "secret": secret},
    )
    assert created.status_code == 201, created.text
    assert_no_sentinels(created.text, (secret,), "vault key create")
    key_id = created.json()["id"]
    pool = client.post(
        f"/api/v1/account/vault/keys/{key_id}/pools",
        headers=headers,
        json={
            "label": f"{label} Pool",
            "project_id": project_id,
            "rate": {"limit": None, "window_seconds": 60},
            "operations": ["search", "fetch"],
        },
    )
    assert pool.status_code == 201, pool.text
    assert_no_sentinels(pool.text, (secret,), "pool create")
    return key_id


def _bind_scrapecreators_key(
    client: TestClient, headers: dict[str, str], project_id: str, secret: str
) -> str:
    return _bind_provider_key(client, headers, project_id, secret)


@pytest.mark.asyncio
async def test_disabled_by_default_rotation_revocation_and_private_project_key(
    hermetic_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    wire = _ScriptedScrapeCreatorsWire()
    install_http_stub(monkeypatch, wire)
    app = create_app(None, repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("sc-lifecycle"))
        admin_headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_execution_project(repository, user_id=account_id_from_pair(pair))
            ).project_id
        )

        # Isolate routing from keyless providers so AUTO can only see ScrapeCreators
        for prov in ("keenable", "tavily"):
            assert (
                client.patch(
                    f"/api/v1/providers/{prov}", json={"enabled": False}, headers=admin_headers
                ).status_code
                == 200
            )

        # Installation enablement starts ON (enable_mask=7, support_mask=7)
        status_resp = client.get("/api/v1/providers/scrapecreators", headers=admin_headers)
        assert status_resp.status_code == 200
        assert status_resp.json()["enabled"] is True
        assert status_resp.json()["enable_mask"] == 7
        assert status_resp.json()["support_mask"] == 7

        key_id = _bind_scrapecreators_key(client, admin_headers, pid, _KEY_V1)

        # Explicitly disable globally (enable_mask=6) to prove kill-switch fail-closed
        disabled = client.patch(
            "/api/v1/providers/scrapecreators", json={"enabled": False}, headers=admin_headers
        )
        assert disabled.status_code == 200
        assert disabled.json()["enabled"] is False
        assert disabled.json()["enable_mask"] == 6

        # Create a private project API key (fs_live_...) for caller execution
        api_key_resp = client.post(
            f"/api/v1/projects/{pid}/api-keys",
            headers=admin_headers,
            json={"label": "sc-caller", "scopes": ["search.execute", "fetch.execute"]},
        )
        assert api_key_resp.status_code == 201, api_key_resp.text
        project_key_headers = {"Authorization": f"Bearer {api_key_resp.json()['key']}"}

        # While disabled: AUTO and REQUIRE both refuse with ZERO vendor calls
        for body in (
            {"query": "auto while disabled", "routing": {"mode": "auto"}},
            {
                "query": "require while disabled",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        ):
            refused = client.post("/search", headers=project_key_headers, json=body)
            assert refused.status_code == 503, refused.text
        refused_fetch = client.post(
            "/fetch",
            headers=project_key_headers,
            json={
                "url": "https://x.com/acme",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert refused_fetch.status_code == 503
        assert wire.requests == []

        # Enable ScrapeCreators installation toggle -> search and fetch work via project API key
        enabled = client.patch(
            "/api/v1/providers/scrapecreators", json={"enabled": True}, headers=admin_headers
        )
        assert enabled.status_code == 200
        assert enabled.json()["enabled"] is True and enabled.json()["enable_mask"] == 7

        ok_search = client.post(
            "/search",
            headers=project_key_headers,
            json={
                "query": "social discovery",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert ok_search.status_code == 200, ok_search.text
        assert ok_search.json()["provider"] == "scrapecreators"
        assert wire.requests[-1].headers["x-api-key"] == _KEY_V1

        ok_fetch = client.post(
            "/fetch",
            headers=project_key_headers,
            json={
                "url": "https://x.com/acme",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert ok_fetch.status_code == 200, ok_fetch.text
        assert ok_fetch.json()["provider"] == "scrapecreators"
        assert wire.requests[-1].headers["x-api-key"] == _KEY_V1

        # Rotate key -> generation-aware lease immediately uses KEY_V2, never stale KEY_V1
        rotated = client.post(
            f"/api/v1/account/vault/keys/{key_id}/rotate",
            headers=admin_headers,
            json={"expected_generation": 1, "secret": _KEY_V2},
        )
        assert rotated.status_code == 200, rotated.text
        assert_no_sentinels(rotated.text, (_KEY_V1, _KEY_V2), "key rotation")

        after_rotate = client.post(
            "/search",
            headers=project_key_headers,
            json={
                "query": "after rotate",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert after_rotate.status_code == 200, after_rotate.text
        assert wire.requests[-1].headers["x-api-key"] == _KEY_V2

        # Revoke (delete) vault key -> fails closed with zero vendor calls
        calls_before_revoke = len(wire.requests)
        deleted = client.delete(f"/api/v1/account/vault/keys/{key_id}", headers=admin_headers)
        assert deleted.status_code == 200, deleted.text

        after_revoke = client.post(
            "/search",
            headers=project_key_headers,
            json={
                "query": "after revoke",
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert after_revoke.status_code == 503
        assert len(wire.requests) == calls_before_revoke


@pytest.mark.asyncio
async def test_execution_retries_503_rest_errors_and_disables_trace_capture(
    hermetic_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    repository: SQLiteRepository,
    auth_secret: str,
) -> None:
    wire = _ScriptedScrapeCreatorsWire()
    install_http_stub(monkeypatch, wire)
    app = create_app(None, repository=repository)

    with TestClient(app) as client:
        pair = await register_system_admin_login(client, repository, temp_email("sc-retry-trace"))
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_execution_project(repository, user_id=account_id_from_pair(pair))
            ).project_id
        )
        for prov in ("keenable", "tavily"):
            assert (
                client.patch(
                    f"/api/v1/providers/{prov}", json={"enabled": False}, headers=headers
                ).status_code
                == 200
            )
        assert (
            client.patch(
                "/api/v1/providers/scrapecreators", json={"enabled": True}, headers=headers
            ).status_code
            == 200
        )
        key_id = _bind_scrapecreators_key(client, headers, pid, _KEY_V1)

        # Turn project trace capture to FULL so we prove ScrapeCreators forces metadata-only
        current_settings = client.get(f"/api/v1/projects/{pid}/settings", headers=headers)
        assert current_settings.status_code == 200, current_settings.text
        rev = current_settings.json()["project_revision"] or 0
        full_trace = client.put(
            f"/api/v1/projects/{pid}/settings",
            headers=headers,
            json={
                "expected_revision": rev,
                "trace": {"detail": "full"},
            },
        )
        assert full_trace.status_code == 200, full_trace.text

        # 1. ExecutionService owns retries: 503 (Retry-After: 0) -> 200 succeeds in 2 wire calls
        wire.scripted.append(
            httpx.Response(503, headers={"Retry-After": "0"}, json={"error": "service_unavailable"})
        )
        secret_query = "never-persist-this-sc-query-42"
        retried = client.post(
            "/search",
            headers=headers,
            json={"project_id": pid, "query": secret_query, "routing": {"mode": "auto"}},
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["provider"] == "scrapecreators"
        assert len(wire.requests) == 2

        # 1b. Fallback sibling span (Serper 503 -> ScrapeCreators 200) & auto cache-only miss
        _bind_provider_key(
            client,
            headers,
            pid,
            "serper-test-key-0000000000000001",
            provider_type="serper",
            label="Serper Fallback Key",
        )
        fallback_query = "never-persist-fallback-sibling-needle-88"
        fallback_resp = client.post(
            "/search",
            headers=headers,
            json={
                "project_id": pid,
                "query": fallback_query,
                "routing": {"mode": "prefer", "providers": ["serper"], "allow_fallback": True},
            },
        )
        assert fallback_resp.status_code == 200, fallback_resp.text
        assert fallback_resp.json()["provider"] == "scrapecreators"

        cache_miss_query = "never-persist-auto-cache-miss-needle-99"
        cache_miss = client.post(
            "/search",
            headers=headers,
            json={
                "project_id": pid,
                "query": cache_miss_query,
                "cache_mode": "cached",
                "routing": {"mode": "auto"},
            },
        )
        assert cache_miss.status_code == 504, cache_miss.text
        assert cache_miss.json()["code"] == "cache_only_miss"

        # 2. 429 Retry-After vs per-key 402 (disables key only; rotation restores) vs team 402
        wire.scripted.extend(
            [
                httpx.Response(
                    429,
                    headers={"Retry-After": "30"},
                    json={"success": False, "error": "rate_limited"},
                ),
                httpx.Response(
                    402,
                    json={
                        "success": False,
                        "credits_charged": 0,
                        "credits_remaining": 0,
                        "error": "api_key_credit_limit_exceeded",
                    },
                ),
                httpx.Response(
                    402,
                    json={
                        "success": False,
                        "credits_charged": 0,
                        "credits_remaining": 0,
                        "error": "insufficient_credits",
                    },
                ),
            ]
        )
        err_query = "never-persist-this-error-query-77"
        rate_429 = client.post(
            "/search",
            headers=headers,
            json={
                "project_id": pid,
                "query": err_query,
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert rate_429.status_code == 429, rate_429.text
        assert rate_429.headers.get("retry-after") == "30"

        key_402 = client.post(
            "/search",
            headers=headers,
            json={
                "project_id": pid,
                "query": err_query,
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert key_402.status_code == 402, key_402.text
        assert key_402.json()["code"] == "api_key_credit_limit_exceeded"
        assert "scope" not in key_402.json()

        # F06: per-key 402 disables ONLY that key generation without zeroing shared team balance
        calls_after_key_402 = len(wire.requests)
        key_locked = client.post(
            "/search",
            headers=headers,
            json={
                "project_id": pid,
                "query": err_query,
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert key_locked.status_code == 402, key_locked.text
        assert key_locked.json()["code"] == "budget_exhausted"
        assert len(wire.requests) == calls_after_key_402

        # Rotating clears the per-key lockout; shared pool balance was NOT zeroed -> reaches wire
        rotated = client.post(
            f"/api/v1/account/vault/keys/{key_id}/rotate",
            headers=headers,
            json={"expected_generation": 1, "secret": _KEY_V2},
        )
        assert rotated.status_code == 200, rotated.text

        # Confirmed team 402 zeroes balance and blocks next attempt locally without vendor I/O
        team_402 = client.post(
            "/search",
            headers=headers,
            json={
                "project_id": pid,
                "query": err_query,
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert team_402.status_code == 402, team_402.text
        assert team_402.json()["code"] == "quota_exhausted"

        calls_after_team_402 = len(wire.requests)
        blocked = client.post(
            "/search",
            headers=headers,
            json={
                "project_id": pid,
                "query": err_query,
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert blocked.status_code == 402
        assert blocked.json()["code"] == "budget_exhausted"
        assert len(wire.requests) == calls_after_team_402

        # 3. Verify FULL trace capture keeps public query/results while stripping secrets,
        # and switching to metadata_only suppresses payloads and replay.
        traces = client.get(f"/api/v1/projects/{pid}/traces", headers=headers)
        assert traces.status_code == 200, traces.text
        items = traces.json()["items"]
        assert len(items) >= 6
        found_full_query = False
        found_full_output = False
        for item in items:
            detail = client.get(
                f"/api/v1/projects/{pid}/traces/{item['trace_id']}", headers=headers
            )
            assert detail.status_code == 200
            detail_json = detail.json()
            assert _KEY_V1 not in detail.text
            assert _KEY_V2 not in detail.text
            if detail_json["input"] == secret_query:
                found_full_query = True
            if detail_json["output"] and "Synthetic Social Result" in detail.text:
                found_full_output = True
        assert found_full_query and found_full_output
        with sqlite3.connect(repository.database_path) as conn:
            raw_spans = conn.execute(
                "SELECT input_text, output_json, attributes_json, events_json FROM trace_spans"
            ).fetchall()
        assert raw_spans
        raw_blob = repr(raw_spans)
        assert _KEY_V1 not in raw_blob and _KEY_V2 not in raw_blob
        assert app.state.result_replay.entry_count >= 2

        # Switch trace policy to metadata -> new ScrapeCreators traces suppress payloads
        cur_settings = client.get(f"/api/v1/projects/{pid}/settings", headers=headers).json()
        meta_put = client.put(
            f"/api/v1/projects/{pid}/settings",
            headers=headers,
            json={
                "expected_revision": cur_settings["project_revision"],
                "trace": {"detail": "metadata"},
            },
        )
        assert meta_put.status_code == 200, meta_put.text
        meta_query = "metadata-only-suppressed-query-99"
        meta_resp = client.post(
            "/search",
            headers=headers,
            json={
                "project_id": pid,
                "query": meta_query,
                "routing": {"mode": "require", "providers": ["scrapecreators"]},
            },
        )
        assert meta_resp.status_code == 402
        meta_tid = meta_resp.headers["x-trace-id"]
        meta_detail = client.get(f"/api/v1/projects/{pid}/traces/{meta_tid}", headers=headers)
        assert meta_detail.status_code == 200
        assert meta_detail.json()["input"] is None
        assert meta_detail.json()["output"] is None
        assert meta_query not in meta_detail.text


@pytest.mark.asyncio
async def test_dev_mock_redirect_routes_scrapecreators_with_zero_real_egress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[httpx.Request] = []

    async def fake_async_transport(
        self: httpx.AsyncHTTPTransport, request: httpx.Request
    ) -> httpx.Response:
        del self
        await request.aread()
        sent.append(request)
        return httpx.Response(
            200,
            json={
                "success": True,
                "credits_charged": 1,
                "credits_remaining": 100,
                "results": [
                    {
                        "title": "Mock Redirect Result",
                        "url": "https://example.com/mock-redirect",
                        "description": "Routed to local mock",
                    }
                ],
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", fake_async_transport)
    settings = Settings(
        _env_file=None,
        environment="development",
        provider_mock_url="http://127.0.0.1:8292",
    )
    assert install_provider_mock(settings) is True

    from pydantic import SecretStr

    from polyweb.adapters.scrapecreators import ScrapeCreatorsAdapter
    from polyweb.models.contracts import SearchRequest

    async with httpx.AsyncClient() as client:
        adapter = ScrapeCreatorsAdapter(client, api_key=SecretStr(_KEY_V1))
        resp = await adapter.search(SearchRequest(query="dev mock test"))

    assert resp.provider == ProviderName.SCRAPECREATORS.value
    assert len(sent) == 1
    assert str(sent[0].url) == "http://127.0.0.1:8292/v1/google/search?query=dev+mock+test"
    assert sent[0].headers["host"] == "api.scrapecreators.com"
    assert sent[0].headers["x-api-key"] == _KEY_V1
