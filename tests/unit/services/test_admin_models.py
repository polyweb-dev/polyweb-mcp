"""Unit tests for AdminModelsClient and inline secret error scrubbing."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import SecretStr

from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services.admin_client import scrub_client_error
from polyweb.services.admin_models import AdminModelsClient, _iter_inline_secrets
from polyweb.services.api_client import (
    ClientErrorCode,
    ClientErrorPayload,
    PolywebApiClient,
    PolywebClientError,
)

_PID = UUID("11111111-1111-1111-1111-111111111111")


class _StubClient:
    def __init__(self, responses: dict[tuple[str, str], Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, Any]] = []

    async def request_json(self, method: str, path: str, **kw: Any) -> Any:
        self.calls.append((method, path, kw))
        val = self.responses[(method, path)]
        if isinstance(val, Exception):
            raise val
        return val


def _blank_binding() -> dict[str, Any]:
    return {
        "enabled": False,
        "deployment_mode": "custom",
        "provider_preset": "custom",
        "backend": "none",
    }


@pytest.mark.asyncio
async def test_admin_models_client_endpoints_and_error_scrubbing() -> None:
    secret = "sk-top-secret-models-9999"
    sys_payload = {
        "revision": 1,
        "vault_revision": 0,
        "allow_private_endpoints": True,
        "embedding": _blank_binding(),
        "rerank": _blank_binding(),
        "decisions": {
            "enabled": False,
            "deployment_mode": "local",
            "provider_preset": "custom",
            "backend": "heuristic",
        },
        "llm": None,
        "presets": [],
    }
    proj_payload = {
        "project_id": str(_PID),
        "revision": 1,
        "vault_revision": 0,
        "system_defaults": {k: v for k, v in sys_payload.items() if k != "presets"},
    }
    disc_payload = {
        "ok": True,
        "models": [],
        "provider_preset": "openai",
        "capability": "llm",
        "fetched_at": datetime.now(UTC).isoformat(),
    }
    err = PolywebClientError(
        ClientErrorPayload(
            code=ClientErrorCode.VALIDATION_ERROR,
            detail=f"failed with {secret}",
            retryable=False,
        )
    )
    stub = _StubClient(
        {
            ("GET", "/api/v1/system/models/config"): sys_payload,
            ("PUT", "/api/v1/system/models/config"): sys_payload,
            ("POST", "/api/v1/system/models/discover"): disc_payload,
            ("POST", "/api/v1/system/models/test-connection"): err,
            ("GET", f"/api/v1/projects/{_PID}/models/config"): proj_payload,
            ("PUT", f"/api/v1/projects/{_PID}/models/config"): proj_payload,
        }
    )
    client = AdminModelsClient(cast(PolywebApiClient, stub))

    assert (await client.get_system_models_config()).revision == 1
    upd = mr.SystemModelsConfigUpdate(
        expected_revision=1,
        llm=mr.CapabilityBindingUpdate(
            enabled=True,
            provider_preset="openai",
            backend="openai_compat",
            base_url="https://api.openai.com/v1",
            api_key=SecretStr(secret),
        ),
    )
    assert _iter_inline_secrets(upd) == [secret]
    assert (await client.put_system_models_config(upd)).revision == 1
    assert (
        await client.discover_models(
            md.ModelDiscoveryRequest(
                capability="llm", provider_preset="openai", api_key=SecretStr(secret)
            )
        )
    ).ok
    assert (await client.get_project_models_config(_PID)).revision == 1
    assert (
        await client.put_project_models_config(
            _PID, mr.ProjectModelsOverrideUpdate(expected_revision=1, llm=None)
        )
    ).revision == 1

    with pytest.raises(PolywebClientError) as exc_info:
        await client.test_model_connection(
            md.ModelConnectionTestRequest(capability="llm", api_key=SecretStr(secret))
        )
    assert secret not in str(exc_info.value)
    assert secret not in scrub_client_error(err, [secret]).payload.detail
