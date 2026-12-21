"""Unit tests for the Model & Intelligence Registry HTTP router and secret scrubbing."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
from fastapi import FastAPI, Request
from pytest import MonkeyPatch, mark

from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.models import projects as pm
from polyweb.models import users
from polyweb.persistence.storage import SQLiteRepository
from polyweb.routers import api
from polyweb.routers import models as mod_router
from polyweb.services import authorization, model_discovery, model_probes, model_registry
from polyweb.services import settings as ss

_NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
_PID = uuid4()
_SYS_CFG = "/api/v1/system/models/config"
_DISC = "/api/v1/system/models/discover"
_PROBE = "/api/v1/system/models/test-connection"
_PRJ_CFG = f"/api/v1/projects/{_PID}/models/config"
_ADM = users.UserPrincipal(
    id=uuid4(), email="a@x.io", session_id=uuid4(), is_active=True, is_verified=True
)
_MEM = _ADM.model_copy(update={"id": uuid4(), "email": "m@x.io"})
_DEN = authorization.AuthorizationDenied(
    pm.AuthorizationDecision(
        allowed=False,
        required_permission=pm.PermissionAction.SYSTEM_SETTINGS_WRITE,
        scope_type=pm.ScopeType.SYSTEM,
    )
)
_SYS_MODEL = mr.SystemModelsConfig(revision=2, vault_revision=1)
_PRJ_MODEL = mr.ProjectModelsOverrideConfig(project_id=_PID, revision=1, vault_revision=0)
_DISC_RESP = md.ModelDiscoveryResponse(
    ok=True,
    models=[
        md.DiscoveredModel(
            id="openai/text-embedding-3-small",
            name="Text Embedding 3 Small",
            provider="openrouter",
            capabilities=("embedding",),
            raw_id="openai/text-embedding-3-small",
        )
    ],
    provider_preset="openrouter",
    capability="embedding",
    endpoint_url="https://openrouter.ai/api/v1/embeddings/models",
    fetched_at=_NOW,
)
_PROBE_RESP = md.ModelConnectionTestResponse(
    ok=True,
    capability="embedding",
    latency_ms=12.3,
    dimensions=512,
    details="Embedding probe succeeded",
    tested_at=_NOW,
)
_ROUTES = (
    ("GET", _SYS_CFG, None),
    ("PUT", _SYS_CFG, {"expected_revision": 2, "allow_private_endpoints": True}),
    ("POST", _DISC, {"capability": "embedding", "provider_preset": "openrouter"}),
    ("POST", _PROBE, {"capability": "embedding"}),
    ("GET", _PRJ_CFG, None),
    ("PUT", _PRJ_CFG, {"expected_revision": 1, "rerank": None}),
)


class _Repo(SQLiteRepository):
    def __init__(self) -> None:
        self._p = None


def _app(actor: object = _ADM, repo: object = None) -> FastAPI:
    app = FastAPI()
    app.state.repository = repo
    app.state.secret_store = None
    app.state.cache = None

    @app.middleware("http")
    async def _mw(req: Request, nxt):
        if actor is not None:
            req.state.user = actor
        return await nxt(req)

    mod_router.register_models_routes(app)
    return app


def _cli(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@mark.asyncio
async def test_models_router_openapi_mount_and_auth_boundaries(monkeypatch: MonkeyPatch) -> None:
    schema = api.create_app([]).openapi()
    paths, raw = schema["paths"], json.dumps(schema).lower()
    ops = [s["operationId"] for p in paths.values() for s in p.values() if isinstance(s, dict)]
    assert len(ops) == len(set(ops)) and "crd" not in raw and "normalized_credit" not in raw
    for expected_path in (
        "/api/v1/system/models/config",
        "/api/v1/system/models/discover",
        "/api/v1/system/models/test-connection",
        "/api/v1/projects/{project_id}/models/config",
    ):
        assert expected_path in paths

    # Unauthenticated -> 401 on every models route
    async with _cli(_app(actor=None, repo=_Repo())) as cli:
        for method, url, body in _ROUTES:
            resp = await cli.request(method, url, json=body)
            assert resp.status_code == 401 and resp.headers["www-authenticate"] == "Bearer"

    # Unauthorized -> 403 on every models route
    async def _deny(*_a: object, **_k: object) -> object:
        raise _DEN

    monkeypatch.setattr(model_registry.ModelRegistryService, "get_system_models", _deny)
    monkeypatch.setattr(model_registry.ModelRegistryService, "update_system_models", _deny)
    monkeypatch.setattr(model_registry.ModelRegistryService, "get_project_models", _deny)
    monkeypatch.setattr(model_registry.ModelRegistryService, "update_project_models", _deny)
    monkeypatch.setattr(model_discovery, "discover_models", _deny)
    monkeypatch.setattr(model_probes, "test_model_connection", _deny)
    async with _cli(_app(actor=_MEM, repo=_Repo())) as cli:
        for method, url, body in _ROUTES:
            resp = await cli.request(method, url, json=body)
            assert resp.status_code == 403 and resp.json() == {"detail": "forbidden"}


@mark.asyncio
async def test_models_router_happy_paths_conflicts_and_secret_scrubbing(
    monkeypatch: MonkeyPatch,
) -> None:
    async def _get_sys(_self: object, _p: object) -> mr.SystemModelsConfig:
        return _SYS_MODEL

    async def _put_sys(
        _self: object, _p: object, _b: object, **_k: object
    ) -> mr.SystemModelsConfig:
        return _SYS_MODEL.model_copy(update={"revision": 3})

    async def _get_prj(_self: object, _p: object, _pid: object) -> mr.ProjectModelsOverrideConfig:
        return _PRJ_MODEL

    async def _put_prj(
        _self: object, _p: object, _pid: object, _b: object, **_k: object
    ) -> mr.ProjectModelsOverrideConfig:
        return _PRJ_MODEL.model_copy(update={"revision": 2})

    async def _disc(*_a: object, **_k: object) -> md.ModelDiscoveryResponse:
        return _DISC_RESP

    async def _prb(*_a: object, **_k: object) -> md.ModelConnectionTestResponse:
        return _PROBE_RESP

    monkeypatch.setattr(model_registry.ModelRegistryService, "get_system_models", _get_sys)
    monkeypatch.setattr(model_registry.ModelRegistryService, "update_system_models", _put_sys)
    monkeypatch.setattr(model_registry.ModelRegistryService, "get_project_models", _get_prj)
    monkeypatch.setattr(model_registry.ModelRegistryService, "update_project_models", _put_prj)
    monkeypatch.setattr(model_discovery, "discover_models", _disc)
    monkeypatch.setattr(model_probes, "test_model_connection", _prb)

    app = _app(repo=_Repo())
    async with _cli(app) as cli:
        r_sys = await cli.get(_SYS_CFG)
        assert r_sys.status_code == 200
        data_sys = r_sys.json()
        assert data_sys["revision"] == 2
        assert isinstance(data_sys["allow_private_endpoints"], bool)
        assert len(data_sys["presets"]) == len(mr.MODEL_PROVIDER_PRESETS)

    # Verify unified POLYWEB_ALLOW_PRIVATE_ENDPOINTS + legacy cache alias propagation to service.
    seen_priv: list[bool] = []
    orig_init = model_registry.ModelRegistryService.__init__

    def _capture_init(self: model_registry.ModelRegistryService, *a: Any, **kw: Any) -> None:
        seen_priv.append(bool(kw.get("allow_private_endpoints")))
        orig_init(self, *a, **kw)

    monkeypatch.setattr(model_registry.ModelRegistryService, "__init__", _capture_init)
    async with _cli(app) as cli:
        for state_attr, val, exp in (
            ("allow_private_endpoints", False, False),
            ("allow_private_endpoints", True, True),
            ("cache_allow_private_endpoints", True, True),
        ):
            for k in ("allow_private_endpoints", "cache_allow_private_endpoints"):
                if hasattr(app.state, k):
                    delattr(app.state, k)
            setattr(app.state, state_attr, val)
            assert (await cli.get(_SYS_CFG)).status_code == 200
            assert seen_priv[-1] is exp
        for k in ("allow_private_endpoints", "cache_allow_private_endpoints"):
            if hasattr(app.state, k):
                delattr(app.state, k)
    monkeypatch.setattr(model_registry.ModelRegistryService, "__init__", orig_init)

    async with _cli(app) as cli:
        r_put = await cli.put(
            _SYS_CFG, json={"expected_revision": 2, "allow_private_endpoints": False}
        )
        assert r_put.status_code == 200 and r_put.json()["revision"] == 3

        r_disc = await cli.post(
            _DISC, json={"capability": "embedding", "provider_preset": "openrouter"}
        )
        assert r_disc.status_code == 200
        assert r_disc.json()["models"][0]["id"] == "openai/text-embedding-3-small"

        r_prb = await cli.post(_PROBE, json={"capability": "embedding"})
        assert r_prb.status_code == 200 and r_prb.json()["dimensions"] == 512

        r_pg = await cli.get(_PRJ_CFG)
        assert r_pg.status_code == 200 and r_pg.json()["project_id"] == str(_PID)

        r_pp = await cli.put(_PRJ_CFG, json={"expected_revision": 1, "rerank": None})
        assert r_pp.status_code == 200 and r_pp.json()["revision"] == 2

        # 422 validation errors MUST never leak top-level or nested `api_key`!
        bad_nested = (
            b'{"expected_revision":0,"rerank":'
            b'{"enabled":true,"backend":"fastembed","api_key":"sk-nested-leak-77"}}'
        )
        bad_payloads = (
            (
                "POST",
                _DISC,
                b'{"capability":"bogus","api_key":"sk-disc-leak-99"}',
                "sk-disc-leak-99",
            ),
            (
                "POST",
                _PROBE,
                b'{"capability":"rerank","dimensions":512,"api_key":"sk-probe-leak-88"}',
                "sk-probe-leak-88",
            ),
            ("PUT", _SYS_CFG, bad_nested, "sk-nested-leak-77"),
            (
                "PUT",
                _PRJ_CFG,
                b'{"expected_revision":"bad","embedding":{"api_key":"sk-proj-leak-66"}}',
                "sk-proj-leak-66",
            ),
        )
        for method, url, raw_body, secret in bad_payloads:
            r422 = await cli.request(
                method, url, content=raw_body, headers={"content-type": "application/json"}
            )
            assert r422.status_code == 422 and secret not in r422.text
            assert all(set(it) == {"loc", "msg", "type"} for it in r422.json()["detail"])

        # CAS 409 conflict & ValueError SSRF 422 with secret scrubbing
        async def _conflict(*_a: object, **_k: object) -> object:
            raise ss.SettingsRevisionConflict()

        monkeypatch.setattr(model_registry.ModelRegistryService, "update_system_models", _conflict)
        r409 = await cli.put(
            _SYS_CFG, json={"expected_revision": 0, "allow_private_endpoints": False}
        )
        assert r409.status_code == 409 and "SETTINGS_REVISION_CONFLICT" in r409.text

        async def _ssrf_val(*_a: object, **_k: object) -> object:
            raise ValueError("private endpoint http://127.0.0.1:11434 blocked sk-val-secret-55")

        monkeypatch.setattr(model_registry.ModelRegistryService, "update_system_models", _ssrf_val)
        r_ssrf = await cli.put(
            _SYS_CFG,
            json={
                "expected_revision": 2,
                "embedding": {
                    "enabled": True,
                    "backend": "openai_compat",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "api_key": "sk-val-secret-55",
                },
            },
        )
        assert r_ssrf.status_code == 422
        assert "sk-val-secret-55" not in r_ssrf.text and "127.0.0.1" not in r_ssrf.text
        assert "[REDACTED]" in r_ssrf.text

        # Missing repository -> 503
        app.state.repository = None
        app.state.auth_service = SimpleNamespace(repository=None)
        assert (await cli.get(_SYS_CFG)).status_code == 503
