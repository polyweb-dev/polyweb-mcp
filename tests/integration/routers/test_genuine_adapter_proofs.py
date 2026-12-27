"""Genuine-adapter proofs for the encrypted-DB data path (RTC iteration 2).

No stub adapters, no registry bypass, no ``lambda _c:`` doubles: every proof
drives the REAL adapter classes. The only test double is the HTTP wire itself
(a transport-level stub serving canned per-vendor payloads), which is the
mandated offline pattern — adapter construction, key handling, normalization,
and routing all run genuine production code.

- Wire validation: canned payloads satisfy each genuine adapter with an
  explicit key, proving the stub contracts before the app-level proofs.
- Proof 1a (AC-1/AC-8): create a vault key and project pool, then construct
  the adapter on demand through ``/search`` without an env/``.env``/keyring
  key. Keenable additionally proves keyed use on the wire.
- Proof 1b (AC-3/AC-7/AC-8): persist key and pool -> full app restart ->
  ``/search`` routes without a preceding probe and the vendor call carries
  the encrypted sentinel (proving provenance, not env/keyring).
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient
from pydantic import SecretStr

from polyweb.adapters.brave import BraveAdapter
from polyweb.adapters.exa import ExaAdapter
from polyweb.adapters.firecrawl import FirecrawlAdapter
from polyweb.adapters.keenable import KeenableAdapter
from polyweb.adapters.parallel import ParallelAdapter
from polyweb.adapters.scrapecreators import ScrapeCreatorsAdapter
from polyweb.adapters.serper import SerperAdapter
from polyweb.adapters.tavily import TavilyAdapter
from polyweb.adapters.tinyfish import TinyfishAdapter
from polyweb.adapters.youcom import YoucomAdapter
from polyweb.configuration.config import get_settings
from polyweb.infrastructure.secrets import PROVIDER_ENV_VARS, ProviderName
from polyweb.models.contracts import SearchRequest
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers.api import create_app
from tests.encrypted_secrets_helpers import SENTINEL_PROVIDER_KEYS, assert_no_sentinels
from tests.fixtures.auth import (
    account_id_from_pair,
    raw_auth_headers,
    register_system_admin_login,
    temp_email,
)
from tests.fixtures.execution import FIXTURE_ACTOR, seed_execution_project
from tests.integration.services.oauth.oauth_stubs import install_http_stub

PASSPHRASE = "genuine-proof-passphrase-9f31"


def _create_bound_provider(
    client: TestClient, project_id: str, provider: str, secret: str, headers: dict[str, str]
) -> httpx.Response:
    key = client.post(
        "/api/v1/account/vault/keys",
        headers=headers,
        json={"provider_type": provider, "label": "Proof key", "secret": secret},
    )
    assert key.status_code == 201, key.text
    assert_no_sentinels(key.text, (secret,), "vault key creation")
    pool = client.post(
        f"/api/v1/account/vault/keys/{key.json()['id']}/pools",
        headers=headers,
        json={
            "label": "Proof pool",
            "project_id": project_id,
            "rate": {"limit": None, "window_seconds": 60},
            "operations": ["search"],
        },
    )
    assert pool.status_code == 201, pool.text
    assert_no_sentinels(pool.text, (secret,), "pool creation")
    return key


_GENUINE_ADAPTERS = {
    ProviderName.BRAVE: BraveAdapter,
    ProviderName.EXA: ExaAdapter,
    ProviderName.FIRECRAWL: FirecrawlAdapter,
    ProviderName.KEENABLE: KeenableAdapter,
    ProviderName.PARALLEL: ParallelAdapter,
    ProviderName.SCRAPECREATORS: ScrapeCreatorsAdapter,
    ProviderName.SERPER: SerperAdapter,
    ProviderName.TAVILY: TavilyAdapter,
    ProviderName.TINYFISH: TinyfishAdapter,
    ProviderName.YOU: YoucomAdapter,
}

#: host fragment identifying each vendor's search traffic on the wire.
_HOST_FRAG = {
    ProviderName.BRAVE: "brave",
    ProviderName.EXA: "exa",
    ProviderName.FIRECRAWL: "firecrawl",
    ProviderName.KEENABLE: "keenable",
    ProviderName.PARALLEL: "api.parallel.ai",
    ProviderName.SCRAPECREATORS: "api.scrapecreators.com",
    ProviderName.SERPER: "serper",
    ProviderName.TAVILY: "tavily",
    ProviderName.TINYFISH: "tinyfish",
    ProviderName.YOU: "ydc-index",
}

#: credential header each genuine adapter must send (case-insensitive lookup).
_AUTH_HEADER = {
    ProviderName.BRAVE: "x-subscription-token",
    ProviderName.EXA: "x-api-key",
    ProviderName.FIRECRAWL: "authorization",
    ProviderName.KEENABLE: "x-api-key",
    ProviderName.PARALLEL: "x-api-key",
    ProviderName.SCRAPECREATORS: "x-api-key",
    ProviderName.SERPER: "x-api-key",
    ProviderName.TAVILY: "authorization",
    ProviderName.TINYFISH: "x-api-key",
    ProviderName.YOU: "x-api-key",
}


def _json(payload: dict) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _result(url: str, **extra: object) -> dict:
    item = {"title": f"Proof result {url}", "url": url}
    item.update(extra)
    return item


class _VendorWire:
    """Transport-level stub: records every request, serves canned vendor search.

    Unknown routes answer 404 so unexpected egress fails loudly instead of
    silently succeeding. Install with :func:`install_http_stub`, which lets
    loopback (TestClient) traffic through untouched.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host, path = request.url.host, request.url.path
        if "tavily" in host and path == "/search":
            return _json(
                {
                    "results": [_result("https://example.com/tavily", content="tavily snippet")],
                    "usage": {"credits": 1},
                    "request_id": "tav-1",
                }
            )
        if "brave" in host and path.endswith("/web/search"):
            return _json(
                {
                    "web": {
                        "results": [
                            _result("https://example.com/brave", description="brave snippet")
                        ]
                    }
                }
            )
        if "firecrawl" in host and path == "/v2/search":
            return _json(
                {
                    "success": True,
                    "data": {
                        "web": [
                            _result(
                                "https://example.com/firecrawl",
                                description="firecrawl snippet",
                            )
                        ]
                    },
                }
            )
        if host == "api.parallel.ai" and path == "/v1/search":
            return _json(
                {
                    "search_id": "par-1",
                    "results": [
                        {
                            "url": "https://example.com/parallel",
                            "title": "Parallel proof result",
                            "excerpts": ["parallel snippet"],
                        }
                    ],
                }
            )
        if "ydc-index" in host and path == "/v1/search":
            return _json(
                {
                    "results": {
                        "web": [
                            {
                                "title": "You proof result",
                                "url": "https://example.com/you",
                                "snippets": ["you snippet"],
                            }
                        ],
                        "news": [],
                    }
                }
            )
        if "keenable" in host and path.startswith("/v1/search"):
            return _json(
                {"results": [_result("https://example.com/keenable", snippet="keenable snippet")]}
            )
        if "exa" in host and path == "/search":
            return _json(
                {
                    "results": [
                        {
                            "title": "Exa proof result",
                            "url": "https://example.com/exa",
                            "id": "r-1",
                            "score": 0.9,
                            "highlights": ["exa snippet"],
                        }
                    ],
                    "costDollars": {"total": 0.01},
                }
            )
        if host == "api.search.tinyfish.ai" and path in ("", "/"):
            return _json(
                {
                    "query": "wire proof",
                    "results": [
                        _result("https://example.com/tinyfish", snippet="tinyfish snippet")
                    ],
                    "total_results": 1,
                    "page": 0,
                }
            )
        if host == "api.scrapecreators.com" and path == "/v1/google/search":
            return _json(
                {
                    "success": True,
                    "credits_charged": 1,
                    "credits_remaining": 100,
                    "results": [
                        {
                            "title": "ScrapeCreators proof result",
                            "url": "https://example.com/scrapecreators",
                            "description": "scrapecreators snippet",
                        }
                    ],
                }
            )
        if host == "google.serper.dev" and path == "/search":
            return _json(
                {
                    "organic": [
                        {
                            "title": "Serper proof result",
                            "link": "https://example.com/serper",
                            "snippet": "serper snippet",
                            "position": 1,
                        }
                    ],
                    "credits": 1,
                }
            )
        return httpx.Response(404, json={"error": "proof-stub-no-route", "path": path})


def _vendor_calls(wire: _VendorWire, provider: ProviderName) -> list[httpx.Request]:
    return [r for r in wire.requests if _HOST_FRAG[provider] in r.url.host]


def _assert_key_on_wire(wire: _VendorWire, provider: ProviderName, sentinel: str) -> None:
    """Fail loudly unless the vendor saw the sentinel in the credential header."""

    calls = _vendor_calls(wire, provider)
    urls = [str(r.url) for r in wire.requests]
    assert calls, f"no vendor call recorded for {provider.value}: {urls}"
    header = _AUTH_HEADER[provider]
    keyed = [r for r in calls if sentinel in r.headers.get(header, "")]
    assert keyed, f"{provider.value} never sent its key via {header}: " + repr(
        [(str(r.url), dict(r.headers)) for r in calls]
    )
    if provider is ProviderName.KEENABLE:
        paths = [r.url.path for r in keyed]
        assert "/v1/search" in paths, f"keenable served keyless/public paths only: {paths}"


@pytest.fixture
def hermetic(monkeypatch, tmp_path):
    """Clean env, isolated cwd, passphrase wiring pinned to tmp_path (vault-only)."""

    monkeypatch.setenv("POLYWEB_ENCRYPTION_KEY", PASSPHRASE)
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
    repo = await SQLiteRepository.open(tmp_path / "genuine-proof.db")
    try:
        yield repo
    finally:
        await repo.close()


# --- Scaffolding validation: canned shapes satisfy the genuine adapters -----


@pytest.mark.asyncio
async def test_canned_wire_shapes_satisfy_genuine_adapters(
    hermetic,
    monkeypatch,
) -> None:
    """Prove every canned payload works with its genuine adapter (explicit key).

    Keys arrive only through the explicit ``api_key`` constructor seam — never
    through env/keyring production resolution — so this validates the stub
    contracts so proofs 1a/1b can only fail on the construction/routing gap,
    never on a malformed canned response.
    """

    wire = _VendorWire()
    install_http_stub(monkeypatch, wire)
    client = httpx.AsyncClient(timeout=30.0)
    try:
        for provider in ProviderName:
            adapter = _GENUINE_ADAPTERS[provider](
                client, api_key=SecretStr(SENTINEL_PROVIDER_KEYS[provider.value])
            )
            assert adapter.name == provider.value
            response = await adapter.search(
                SearchRequest(
                    project_id="00000000-0000-4000-8000-0000000000aa", query="wire proof", limit=3
                )
            )
            assert response.provider == provider.value
            assert len(response.results) == 1, f"{provider.value} returned no results"
            _assert_key_on_wire(wire, provider, SENTINEL_PROVIDER_KEYS[provider.value])
    finally:
        await client.aclose()


# --- Proof 1a: vault key and pool -> on-demand genuine adapter ---------------


@pytest.mark.parametrize("provider", list(ProviderName))
@pytest.mark.asyncio
async def test_put_then_on_demand_test_constructs_genuine_adapter(
    hermetic,
    monkeypatch,
    repository,
    provider,
    auth_secret: str,
) -> None:
    """Create an encrypted key and search without an env/.env/keyring key."""
    # Use one Admin account for write, probe, and search.
    wire = _VendorWire()
    install_http_stub(monkeypatch, wire)
    sentinel = SENTINEL_PROVIDER_KEYS[provider.value]
    app = create_app(None, repository=repository)

    # One TestClient session: exiting the block runs lifespan shutdown, which
    # closes the app-owned shared client, so key creation and search share it.
    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email(f"proof-put-{provider.value}")
        )
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_execution_project(repository, user_id=account_id_from_pair(pair))
            ).project_id
        )
        put = _create_bound_provider(client, pid, provider.value, sentinel, headers)
        assert put.status_code == 201
        assert_no_sentinels(put.text, (sentinel,), "credential creation")
        if provider is ProviderName.SCRAPECREATORS:
            disable = client.patch(
                "/api/v1/providers/scrapecreators", json={"enabled": False}, headers=headers
            )
            assert disable.status_code == 200, disable.text
            disabled = client.post(
                "/search",
                headers=headers,
                json={
                    "project_id": pid,
                    "query": "disabled guard proof",
                    "routing": {"mode": "require", "providers": [provider.value]},
                },
            )
            assert disabled.status_code == 503, disabled.text
            assert _vendor_calls(wire, provider) == []
            enable = client.patch(
                "/api/v1/providers/scrapecreators", json={"enabled": True}, headers=headers
            )
            assert enable.status_code == 200, enable.text
        probe = client.post(
            "/search",
            headers=headers,
            json={
                "project_id": pid,
                "query": "credential probe",
                "routing": {"mode": "require", "providers": [provider.value]},
            },
        )
        search = None
        if provider is ProviderName.KEENABLE and probe.status_code == 200:
            # Isolate the proof: keyless Tavily would otherwise shadow routing.
            disable_tavily = client.patch(
                "/api/v1/providers/tavily", json={"enabled": False}, headers=headers
            )
            assert disable_tavily.status_code == 200, disable_tavily.text
            # A bare 200 also passes silently keyless: prove keyed use on the wire.
            search = client.post(
                "/search",
                json={"project_id": pid, "query": "keenable keyed proof", "limit": 3},
                headers=headers,
            )
    assert probe.status_code == 200, (
        f"genuine {provider.value} on-demand construction failed: {probe.text[:500]}"
    )
    body = probe.json()
    assert body["provider"] == provider.value
    assert body["total_results"] == 1
    _assert_key_on_wire(wire, provider, sentinel)
    assert_no_sentinels(probe.text, (sentinel,), f"{provider.value} probe")

    if provider is ProviderName.KEENABLE:
        assert search is not None
        assert search.status_code == 200, search.text[:500]
        _assert_key_on_wire(wire, provider, sentinel)


# --- Proof 1b: restart -> /search routes through the encrypted key ----------


@pytest.mark.parametrize("provider", list(ProviderName))
@pytest.mark.asyncio
async def test_restart_routes_search_through_encrypted_key(
    hermetic,
    monkeypatch,
    tmp_path,
    provider,
    auth_secret: str,
) -> None:
    """Persist key and pool -> full restart -> /search uses the key."""
    # Use one Admin account. The token works after restart on the same file.
    wire = _VendorWire()
    install_http_stub(monkeypatch, wire)
    sentinel = SENTINEL_PROVIDER_KEYS[provider.value]
    db_path = tmp_path / f"restart-{provider.value}.db"

    first = await SQLiteRepository.open(db_path)
    try:
        app = create_app(None, repository=first)
        with TestClient(app) as client:
            pair = await register_system_admin_login(
                client,
                first,
                temp_email(f"proof-restart-{provider.value}"),
            )
            headers = raw_auth_headers(pair["access_token"])
            pid = str(
                (await seed_execution_project(first, user_id=account_id_from_pair(pair))).project_id
            )
            put = _create_bound_provider(client, pid, provider.value, sentinel, headers)
            assert put.status_code == 201
            assert_no_sentinels(put.text, (sentinel,), "credential creation")
            if provider is ProviderName.SCRAPECREATORS:
                enable = client.patch(
                    "/api/v1/providers/scrapecreators", json={"enabled": True}, headers=headers
                )
                assert enable.status_code == 200, enable.text
            if provider is not ProviderName.KEENABLE:
                # Isolate the proof: keyless Keenable would otherwise shadow routing.
                disable = client.patch(
                    "/api/v1/providers/keenable", json={"enabled": False}, headers=headers
                )
                assert disable.status_code == 200, disable.text
            if provider is not ProviderName.TAVILY:
                # Isolate the proof: keyless Tavily would otherwise shadow routing.
                disable = client.patch(
                    "/api/v1/providers/tavily", json={"enabled": False}, headers=headers
                )
                assert disable.status_code == 200, disable.text
    finally:
        await first.close()

    second = await SQLiteRepository.open(db_path)
    try:
        app = create_app(None, repository=second)
        with TestClient(app) as client:
            search = client.post(
                "/search",
                json={"project_id": pid, "query": "restart routing proof", "limit": 3},
                headers=headers,
            )
    finally:
        await second.close()

    assert search.status_code == 200, (
        f"restart routing failed for {provider.value}: {search.text[:500]}"
    )
    assert search.json()["provider"] == provider.value
    _assert_key_on_wire(wire, provider, sentinel)
    assert_no_sentinels(search.text, (sentinel,), f"{provider.value} search response")


# --- Proof 1c: a POLYWEB_* env key never reaches the wire (AC-V3) --------


@pytest.mark.parametrize("provider", list(ProviderName))
@pytest.mark.asyncio
async def test_env_key_is_ignored_vault_key_reaches_wire(
    hermetic,
    monkeypatch,
    repository,
    provider,
    auth_secret: str,
) -> None:
    """Env decoy set + vault key -> /search sends the vault key, never the env key."""
    # Use one Admin account for write, config, and search.
    wire = _VendorWire()
    install_http_stub(monkeypatch, wire)
    vault_sentinel = SENTINEL_PROVIDER_KEYS[provider.value]
    env_decoy = f"ENV-DECOY-that-must-never-resolve-{provider.value}-9f31"
    monkeypatch.setenv(PROVIDER_ENV_VARS[provider], env_decoy)

    app = create_app(None, repository=repository)
    with TestClient(app) as client:
        pair = await register_system_admin_login(
            client, repository, temp_email(f"proof-env-{provider.value}")
        )
        headers = raw_auth_headers(pair["access_token"])
        pid = str(
            (
                await seed_execution_project(repository, user_id=account_id_from_pair(pair))
            ).project_id
        )
        put = _create_bound_provider(client, pid, provider.value, vault_sentinel, headers)
        assert put.status_code == 201
        assert_no_sentinels(put.text, (vault_sentinel, env_decoy), "credential creation")
        if provider is ProviderName.SCRAPECREATORS:
            enable = client.patch(
                "/api/v1/providers/scrapecreators", json={"enabled": True}, headers=headers
            )
            assert enable.status_code == 200, enable.text
        if provider is not ProviderName.KEENABLE:
            # Isolate the proof: keyless Keenable would otherwise shadow routing.
            disable = client.patch(
                "/api/v1/providers/keenable", json={"enabled": False}, headers=headers
            )
            assert disable.status_code == 200, disable.text
        if provider is not ProviderName.TAVILY:
            # Isolate the proof: keyless Tavily would otherwise shadow routing.
            disable = client.patch(
                "/api/v1/providers/tavily", json={"enabled": False}, headers=headers
            )
            assert disable.status_code == 200, disable.text
        search = client.post(
            "/search",
            json={"project_id": pid, "query": "env ignored proof", "limit": 3},
            headers=headers,
        )

    assert search.status_code == 200, (
        f"vault routing failed for {provider.value}: {search.text[:500]}"
    )
    assert search.json()["provider"] == provider.value
    _assert_key_on_wire(wire, provider, vault_sentinel)
    for request in wire.requests:
        merged = str(request.url) + repr(sorted(request.headers.items()))
        assert env_decoy not in merged, (
            f"{provider.value} leaked the ignored env key onto the wire: {request.url}"
        )
    assert_no_sentinels(search.text, (vault_sentinel, env_decoy), f"{provider.value} search")


# --- Tavily terminal 402 transport (PLAN 4.2/AC6) -----------------------------


def _tavily_402_error():
    from polyweb.infrastructure.resilience import ProviderOperationError
    from polyweb.models.contracts import ProviderError

    return ProviderOperationError(
        ProviderError(
            provider="tavily",
            code="quota_exhausted",
            message="Tavily is out of Credits. Wait until reset or upgrade.",
            retryable=False,
            status_code=402,
        )
    )


def test_tavily_402_rest_transport_shape() -> None:
    """The REST transport renders {"detail": msg, "provider": "tavily"} at 402."""
    from polyweb.routers.api import _provider_operation_error_response

    response = _provider_operation_error_response(_tavily_402_error())
    assert response.status_code == 402
    import json

    body = json.loads(response.body.decode())
    assert body == {
        "detail": "Tavily is out of Credits. Wait until reset or upgrade.",
        "provider": "tavily",
        "code": "quota_exhausted",
        "retryable": False,
        "retry_after_s": None,
        "billed": False,
        "request_id": None,
    }


def test_tavily_402_non_terminal_reraises() -> None:
    """Every non-terminal error re-raises instead of becoming a 402."""
    import pytest

    from polyweb.infrastructure.resilience import ProviderOperationError
    from polyweb.models.contracts import ProviderError
    from polyweb.routers.api import _provider_operation_error_response

    other = ProviderOperationError(
        ProviderError(
            provider="tavily",
            code="rate_limited",
            message="usage limit exceeded",
            retryable=True,
            status_code=429,
        )
    )
    with pytest.raises(ProviderOperationError):
        _provider_operation_error_response(other)


@pytest.mark.asyncio
async def test_tavily_402_fanout_cancels_and_raises() -> None:
    """A held other task is cancelled; the terminal 402 propagates."""
    import asyncio

    import pytest

    from polyweb.infrastructure.resilience import ProviderOperationError
    from polyweb.services.execution import _fanout_outcomes

    async def _held() -> tuple:
        await asyncio.sleep(30)
        return ("other", None, 0, "success", 0, None)

    async def _terminal() -> tuple:
        raise _tavily_402_error()

    tasks = [asyncio.ensure_future(_held()), asyncio.ensure_future(_terminal())]
    with pytest.raises(ProviderOperationError) as excinfo:
        await _fanout_outcomes(tasks)
    assert excinfo.value.error.code == "quota_exhausted"
    assert all(task.done() for task in tasks)


@pytest.mark.asyncio
async def test_tavily_402_single_attempt_zero_debit(
    repository,
) -> None:
    """One vendor attempt, zero debit: the 402 path writes the terminal pool zero."""
    from datetime import UTC, datetime
    from decimal import Decimal

    import httpx
    from pydantic import SecretStr

    from polyweb.configuration.provider_limits import provider_limit_defaults
    from polyweb.infrastructure.resilience import ProviderOperationError
    from polyweb.models.contracts import SearchRequest, UnitKind, UsageOperation
    from polyweb.models.provider_limits import (
        AuthMode,
        LimitCallContext,
        LimitDeniedError,
        LimitOperation,
        NativeUsageSnapshot,
    )
    from polyweb.services.provider_limits import ProviderLimitsService
    from tests.fixtures.execution import attributed_tracked_call as tracked_call

    class _FailingSDK:
        calls = 0

        async def search(self, **kwargs: object) -> object:
            type(self).calls += 1
            # A vendor 402 surfaces as the SDK HTTP status the adapter
            # normalizes to terminal quota_exhausted (PLAN 4.2).
            raise httpx.HTTPStatusError(
                "vendor 402",
                request=httpx.Request("POST", "https://api.tavily.com/search"),
                response=httpx.Response(402),
            )

        async def extract(self, **kwargs: object) -> object:
            raise NotImplementedError

    fixed_at = datetime(2026, 3, 10, 12, 0, 0, tzinfo=UTC)
    service = ProviderLimitsService(
        repository.limits,
        records=[r for r in provider_limit_defaults() if r.provider == "tavily"],
        tier_defaults=None,
        clock=lambda: fixed_at,
    )
    await service.initialize()
    await repository.limits.apply_snapshot(
        NativeUsageSnapshot(
            pool_id="tavily:keyed:credit",
            provider="tavily",
            auth_mode=AuthMode.KEYED,
            native_unit=UnitKind.CREDIT,
            observed_at=fixed_at,
            remaining=Decimal("1000"),
            allowance=Decimal("1000"),
            credential_generation=0,
        )
    )
    client = httpx.AsyncClient(timeout=30.0)
    adapter = TavilyAdapter(client, sdk_client=_FailingSDK(), api_key=SecretStr("tvly-402-1"))
    try:
        with pytest.raises(ProviderOperationError) as excinfo:
            await tracked_call(
                repository,
                adapter,
                lambda running: running.search(
                    SearchRequest(
                        project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=1
                    )
                ),
                operation=UsageOperation.SEARCH,
                request=SearchRequest(
                    project_id="00000000-0000-4000-8000-0000000000aa", query="q", limit=1
                ),
                limits=service,
                attribution=await seed_execution_project(repository),
            )
    finally:
        await adapter.aclose()
        await client.aclose()

    assert _FailingSDK.calls == 1
    assert excinfo.value.error.code == "quota_exhausted"
    pool = await repository.limits.get_pool("tavily:keyed:credit")
    assert pool is not None and pool.remaining == Decimal("0")
    assert pool.source == "vendor_402"
    totals = await repository.limits.crd_usage_totals("tavily")
    assert all(t.normalized_crd == Decimal("0") for t in totals)
    try:
        await service.admit(
            LimitCallContext(
                **FIXTURE_ACTOR,
                provider="tavily",
                operation=LimitOperation.SEARCH,
                auth_mode=AuthMode.KEYED,
                attempt_id="tavily-402-second",
                requested_at=fixed_at,
            )
        )
        raise AssertionError("second pinned admission must deny")
    except LimitDeniedError as denied:
        assert "credits_exhausted" in denied.reasons
    assert _FailingSDK.calls == 1


def test_parallel_402_answers_402_not_500() -> None:
    """Parallel's insufficient balance reaches the caller as a 402 that names the provider."""
    import json

    from polyweb.adapters.parallel import PARALLEL_INSUFFICIENT_BALANCE
    from polyweb.infrastructure.resilience import ProviderOperationError
    from polyweb.models.contracts import ProviderError
    from polyweb.routers.api import _provider_operation_error_response

    response = _provider_operation_error_response(
        ProviderOperationError(
            ProviderError(
                provider="parallel",
                code="insufficient_balance",
                message=PARALLEL_INSUFFICIENT_BALANCE,
                retryable=False,
                status_code=402,
            )
        )
    )
    assert response.status_code == 402
    assert json.loads(bytes(response.body).decode()) == {
        "detail": PARALLEL_INSUFFICIENT_BALANCE,
        "provider": "parallel",
        "code": "insufficient_balance",
        "retryable": False,
        "retry_after_s": None,
        "billed": False,
        "request_id": None,
    }


def test_parallel_fetch_402_answers_402_not_502() -> None:
    """PR #198 Major #2: Parallel's insufficient balance on /fetch must also answer 402, not 502."""
    import json

    from polyweb.adapters.parallel import PARALLEL_INSUFFICIENT_BALANCE
    from polyweb.infrastructure.resilience import ProviderOperationError
    from polyweb.models.contracts import ProviderError
    from polyweb.routers.api import _fetch_provider_error_response

    response = _fetch_provider_error_response(
        ProviderOperationError(
            ProviderError(
                provider="parallel",
                code="insufficient_balance",
                message=PARALLEL_INSUFFICIENT_BALANCE,
                retryable=False,
                status_code=402,
            )
        )
    )
    assert response.status_code == 402
    assert json.loads(bytes(response.body).decode()) == {
        "detail": PARALLEL_INSUFFICIENT_BALANCE,
        "provider": "parallel",
        "code": "insufficient_balance",
        "retryable": False,
        "retry_after_s": None,
        "billed": False,
        "request_id": None,
    }
