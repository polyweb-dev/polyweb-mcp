"""Unit tests for LLM probe, probe orchestrator, RBAC, and slot/SSRF/body-size guards."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.models.projects import PermissionAction
from polyweb.services import model_probes as probes
from tests.unit.services.test_model_discovery import _DiscoveryHarness
from tests.unit.services.test_model_registry import _ADMIN, _SessionVault


def test_llm_endpoint_url_normalization() -> None:
    assert (
        probes._llm_endpoint_url("https://api.cohere.com/v2", "cohere", "/models")
        == "https://api.cohere.com/v1/models"
    )
    assert (
        probes._llm_endpoint_url("https://api.openai.com/v1", "openai", "/chat/completions")
        == "https://api.openai.com/v1/chat/completions"
    )
    assert (
        probes._llm_endpoint_url("https://openrouter.ai", "openrouter", "/chat/completions")
        == "https://openrouter.ai/api/v1/chat/completions"
    )
    assert (
        probes._llm_endpoint_url("http://models", "custom", "/models") == "http://models/v1/models"
    )


async def test_mismatched_preset_and_ssrf_block_before_vault_and_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vault_reads = 0
    http_calls = 0

    class _CountingVault(_SessionVault):
        async def get(self, name: str) -> str | None:
            nonlocal vault_reads
            vault_reads += 1
            return await super().get(name)

        async def get_in_session(self, s: Any, name: str) -> str | None:
            nonlocal vault_reads
            vault_reads += 1
            return await super().get_in_session(s, name)

    def _boom(_req: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        raise AssertionError("HTTP must never be called when protocol or SSRF blocks")

    h = _DiscoveryHarness(vault=_CountingVault({"cache.embedding.r0": "sk-vault-secret-1234"}))
    h.install(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.MockTransport(_boom)) as http:
        # Incompatible preset + backend=None rejects BEFORE vault read or outbound HTTP.
        mismatched: list[tuple[mr.CapabilitySlot, mr.ProviderPresetId]] = [
            ("llm", "tei"),
            ("llm", "local_systemone"),
            ("embedding", "local_systemone"),
        ]
        for cap, preset in mismatched:
            bad = await probes.test_model_connection(
                h.repo,
                h.vault,
                _ADMIN,
                md.ModelConnectionTestRequest(capability=cap, provider_preset=preset),
                http_client=http,
            )
            assert bad.ok is False and bad.error and "not valid" in bad.error
        assert http_calls == 0 and vault_reads == 0

        # SSRF blocks private URLs before vault read or outbound HTTP.
        ssrf = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="embedding",
                provider_preset="ollama",
                backend="openai_compat",
                base_url="http://127.0.0.1:11434/v1",
                model="nomic-embed-text",
            ),
            allow_private_endpoints=False,
            http_client=http,
        )
        assert ssrf.ok is False and ssrf.error and "private" in ssrf.error.lower()
        assert "cache endpoint" not in ssrf.error.lower()
        assert http_calls == 0 and vault_reads == 0


async def test_llm_probe_chat_catalog_errors_redirects_and_size_cap() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        assert req.headers.get("accept-encoding") == "identity"
        if "timeout.example.com" in url:
            raise httpx.ReadTimeout("slow")
        if "redir.example.com" in url:
            return httpx.Response(302, headers={"location": "https://evil.example.com"})
        if "auth.example.com" in url:
            return httpx.Response(401)
        if "huge.example.com" in url:
            return httpx.Response(200, content=b"{" + b" " * (2 * 1024 * 1024 + 64) + b"}")
        if "err200.example.com" in url:
            return httpx.Response(200, json={"error": {"message": "bad key"}})
        if url.endswith("/chat/completions"):
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        if url.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "gpt-4o-mini"}]})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        base_b = mr.CapabilityBinding(
            enabled=True,
            deployment_mode="cloud",
            provider_preset="openai",
            backend="openai_compat",
            base_url="https://api.openai.com/v1",
            model="gpt-4o-mini",
        )
        chat_ok = await probes._probe_llm(base_b, "sk-ok", True, query=None, http_client=http)
        assert chat_ok.ok is True
        cat_ok = await probes._probe_llm(
            base_b.model_copy(update={"model": None}), "sk-ok", True, query=None, http_client=http
        )
        assert cat_ok.ok is True
        err200 = await probes._probe_llm(
            base_b.model_copy(update={"base_url": "https://err200.example.com/v1"}),
            "sk-ok",
            True,
            query=None,
            http_client=http,
        )
        assert err200.ok is False and err200.error and "error payload" in err200.error
        redir = await probes._probe_llm(
            base_b.model_copy(update={"base_url": "https://redir.example.com/v1"}),
            "sk-ok",
            True,
            query=None,
            http_client=http,
        )
        assert redir.ok is False and redir.error and "redirect" in redir.error.lower()
        auth = await probes._probe_llm(
            base_b.model_copy(update={"base_url": "https://auth.example.com/v1"}),
            "sk-ok",
            True,
            query=None,
            http_client=http,
        )
        assert auth.ok is False and auth.error and "401" in auth.error
        tout = await probes._probe_llm(
            base_b.model_copy(update={"base_url": "https://timeout.example.com/v1"}),
            "sk-ok",
            True,
            query=None,
            http_client=http,
        )
        assert tout.ok is False and tout.error and "timed out" in tout.error.lower()
        huge = await probes._probe_llm(
            base_b.model_copy(update={"base_url": "https://huge.example.com/v1", "model": None}),
            "sk-ok",
            True,
            query=None,
            http_client=http,
        )
        assert huge.ok is False and huge.error and "2 MiB" in huge.error
        off = await probes._probe_llm(
            base_b.model_copy(update={"enabled": False}),
            "sk-ok",
            True,
            query=None,
            http_client=http,
        )
        assert off.ok is False
        no_url = await probes._probe_llm(
            base_b.model_copy(update={"base_url": None}),
            "sk-ok",
            True,
            query=None,
            http_client=http,
        )
        assert no_url.ok is False


async def test_test_model_connection_rbac_project_isolation_and_e2e_probes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_auth: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_auth.append(req.headers.get("authorization"))
        if req.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})
        return httpx.Response(404)

    pid = uuid4()
    h = _DiscoveryHarness(vault=_SessionVault())
    reg_svc = h.install(monkeypatch)
    await reg_svc.update_system_models(
        _ADMIN,
        mr.SystemModelsConfigUpdate(
            expected_revision=0,
            embedding=mr.CapabilityBindingUpdate.model_validate(
                {
                    "enabled": True,
                    "provider_preset": "openai",
                    "backend": "openai_compat",
                    "base_url": "https://api.openai.com/v1",
                    "model": "text-embedding-3-small",
                    "api_key": "sk-sys-emb-vault-1111",
                }
            ),
        ),
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        # System probe resolves system vault key and records system write auth check.
        sys_res = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(capability="embedding"),
            http_client=http,
        )
        assert sys_res.ok is True and sys_res.dimensions == 2
        assert h.system_write_calls == 1 and seen_auth[-1] == "Bearer sk-sys-emb-vault-1111"

        # Project probe without override checks SETTINGS_WRITE only and never sends system key.
        proj_res = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(capability="embedding", project_id=pid),
            http_client=http,
        )
        assert proj_res.ok is True
        assert h.checked_permissions[-1] == (PermissionAction.SETTINGS_WRITE,)
        assert seen_auth[-1] is None

        # Project probe with inline api_key checks CREDENTIALS_MANAGE_PRIVATE.
        proj_inline = await probes.test_model_connection(
            h.repo,
            h.vault,
            _ADMIN,
            md.ModelConnectionTestRequest(
                capability="llm",
                provider_preset="openai",
                base_url="https://api.openai.com/v1",
                model="gpt-4o-mini",
                project_id=pid,
                api_key=SecretStr("sk-proj-inline-2222"),
            ),
            http_client=http,
        )
        assert proj_inline.ok is True
        assert h.checked_permissions[-1] == (
            PermissionAction.SETTINGS_WRITE,
            PermissionAction.CREDENTIALS_MANAGE_PRIVATE,
        )
        assert seen_auth[-1] == "Bearer sk-proj-inline-2222"
