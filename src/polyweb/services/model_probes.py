"""Capability-aware live connection probes for Polyweb's shared Model Registry."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

import httpx
from pydantic import SecretStr

from polyweb.adapters.cache_embedding import build_cache_json_headers, resolve_cache_http_client
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.models.projects import PermissionAction
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin as ca
from polyweb.services import model_discovery as disc
from polyweb.services import model_discovery_targets as tgt
from polyweb.services import model_probes_semantic as sem
from polyweb.services import model_registry as reg
from polyweb.services import settings as ss

_DEFAULT_LLM_PROMPT: Final[str] = "Reply with ok."
_NON_HTTP_BACKENDS: Final[frozenset[str]] = frozenset(
    {"none", "fastembed", "heuristic", "systemone_mock"}
)


def _llm_endpoint_url(base_url: str, preset: mr.ProviderPresetId, suffix: str) -> str:
    if preset == "cohere" and suffix == "/models":
        root = tgt._strip_suffixes(
            base_url, ("/compatibility/v1", "/compatibility", "/v1/models", "/v2", "/v1")
        )
        return f"{root}/v1/models"
    origin, path = tgt._split_origin_path(base_url)
    if path.endswith(suffix):
        return f"{origin}{path}"
    if preset == "openrouter" and not path.endswith(("/api/v1", "/v1")):
        return f"{origin}{path}/api/v1{suffix}"
    if path.endswith(("/v1", "/openai", "/api/v1")):
        return f"{origin}{path}{suffix}"
    return f"{origin}{path}/v1{suffix}"


def _build_llm_probe_request(
    valid_base: str,
    draft: mr.CapabilityBinding,
    headers: Mapping[str, str],
    timeout: httpx.Timeout,
    query: str | None,
) -> httpx.Request:
    if draft.model:
        url = _llm_endpoint_url(valid_base, draft.provider_preset, "/chat/completions")
        body: dict[str, object] = {
            "model": draft.model,
            "messages": [{"role": "user", "content": query or _DEFAULT_LLM_PROMPT}],
            "max_tokens": 8,
        }
        return httpx.Request(
            "POST", url, json=body, headers=headers, extensions={"timeout": timeout.as_dict()}
        )
    url = _llm_endpoint_url(valid_base, draft.provider_preset, "/models")
    return httpx.Request("GET", url, headers=headers, extensions={"timeout": timeout.as_dict()})


def _validate_llm_probe_payload(parsed: object, *, has_model: bool) -> str | None:
    if not isinstance(parsed, Mapping):
        return "LLM endpoint returned an unexpected response."
    if parsed.get("error"):
        return "LLM endpoint returned an error payload."
    if has_model:
        choices = parsed.get("choices")
        if not isinstance(choices, list) or not choices:
            return "LLM chat probe response is missing choices."
        return None
    if not isinstance(parsed.get("data"), list) and not isinstance(parsed.get("models"), list):
        return "LLM catalog probe response is missing models list."
    return None


async def _send_llm_probe_json(
    client: httpx.AsyncClient, req: httpx.Request
) -> tuple[object | None, str | None]:
    try:
        resp = await client.send(req, auth=None, follow_redirects=False, stream=True)
        try:
            if 300 <= resp.status_code < 400:
                msg = (
                    f"LLM endpoint returned redirect (HTTP {resp.status_code}), "
                    "which is blocked for security."
                )
                return None, msg
            if not (200 <= resp.status_code < 300):
                return None, f"LLM endpoint returned HTTP {resp.status_code}."
            raw_body = await disc.read_bounded_body(resp)
        finally:
            await resp.aclose()
        return json.loads(raw_body.decode("utf-8")), None
    except disc.CatalogTooLargeError:
        return None, "LLM probe response exceeded the 2 MiB size limit."
    except (httpx.HTTPError, OSError, UnicodeDecodeError, ValueError) as exc:
        return None, sem._format_probe_exception(exc, "LLM")


async def _probe_llm(
    draft: mr.CapabilityBinding,
    api_key: str | None,
    allow_priv: bool,
    *,
    query: str | None,
    http_client: httpx.AsyncClient | None,
) -> sem._ProbeOutcome:
    if not draft.enabled or draft.backend == "none":
        return sem._ProbeOutcome(ok=False, error="LLM backend is disabled or set to 'none'.")
    if draft.backend != "openai_compat":
        return sem._ProbeOutcome(
            ok=False, error=f"LLM backend {draft.backend!r} is not supported for live probes."
        )
    try:
        valid_base = (
            cm.validate_model_endpoint_url(draft.base_url, allow_private=allow_priv)
            if draft.base_url
            else None
        )
        headers = {
            **build_cache_json_headers(api_key),
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
    except ValueError as exc:
        msg = reg.sanitize_model_error(str(exc), secrets=(api_key,), fallback="LLM probe failed.")
        return sem._ProbeOutcome(ok=False, error=msg)
    if valid_base is None:
        return sem._ProbeOutcome(ok=False, error="LLM base URL is required.")
    client, owns_client, timeout = resolve_cache_http_client(draft.timeout_ms / 1000.0, http_client)
    try:
        req = _build_llm_probe_request(valid_base, draft, headers, timeout, query)
        parsed, fetch_err = await _send_llm_probe_json(client, req)
    finally:
        if owns_client:
            await client.aclose()
    if fetch_err is not None:
        return sem._ProbeOutcome(ok=False, error=fetch_err)
    if (err := _validate_llm_probe_payload(parsed, has_model=bool(draft.model))) is not None:
        return sem._ProbeOutcome(ok=False, error=err)
    return sem._ProbeOutcome(ok=True, details=f"LLM probe succeeded ({draft.model or 'catalog'}).")


async def _dispatch_slot_probe(
    slot: mr.CapabilitySlot,
    draft: mr.CapabilityBinding,
    api_key: str | None,
    allow_priv: bool,
    *,
    query: str | None,
    documents: Sequence[str] | None,
    choices: Sequence[str] | None,
    http_client: httpx.AsyncClient | None,
) -> sem._ProbeOutcome:
    if slot == "embedding":
        return await sem._probe_embedding(
            draft, api_key, allow_priv, query=query, http_client=http_client
        )
    if slot == "rerank":
        return await sem._probe_rerank(
            draft, api_key, allow_priv, query=query, documents=documents, http_client=http_client
        )
    if slot == "decisions":
        return await sem._probe_decisions(
            draft, api_key, allow_priv, query=query, choices=choices, http_client=http_client
        )
    return await _probe_llm(draft, api_key, allow_priv, query=query, http_client=http_client)


def _finalize_probe_response(
    slot: mr.CapabilitySlot,
    outcome: sem._ProbeOutcome,
    *,
    started_at: float,
    secrets: Sequence[str | None],
) -> md.ModelConnectionTestResponse:
    elapsed_ms = round(max(0.0, (time.perf_counter() - started_at) * 1000.0), 2)
    details = (
        reg.sanitize_model_error(
            outcome.details, secrets=secrets, fallback="Connection probe succeeded"
        )
        if outcome.details is not None
        else None
    )
    error = (
        reg.sanitize_model_error(outcome.error, secrets=secrets, fallback="Connection probe failed")
        if outcome.error is not None
        else None
    )
    decision = (
        sem.scrub_decision_mapping(outcome.decision, secrets)
        if outcome.decision is not None
        else None
    )
    return md.ModelConnectionTestResponse(
        ok=outcome.ok,
        capability=slot,
        latency_ms=elapsed_ms,
        dimensions=outcome.dimensions,
        configured_dimensions=outcome.configured_dimensions,
        dimension_mismatch=outcome.dimension_mismatch,
        score=outcome.score,
        decision=decision,
        details=details,
        error=error,
        tested_at=datetime.now(UTC),
    )


async def test_connection(
    registry: reg.ModelRegistryService,
    slot: mr.CapabilitySlot,
    draft_binding: mr.CapabilityBinding,
    *,
    inline_api_key: SecretStr | None = None,
    project_id: UUID | None = None,
    allow_private_endpoints: bool | None = None,
    query: str | None = None,
    documents: Sequence[str] | None = None,
    choices: Sequence[str] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> md.ModelConnectionTestResponse:
    """Validate protocol, enforce SSRF first, resolve same-origin secret, and probe binding."""
    t0 = time.perf_counter()
    inline_raw = ca.clean_secret(inline_api_key)
    if draft_binding.backend not in mr.SLOT_ALLOWED_PROTOCOLS[slot]:
        msg = f"Backend {draft_binding.backend!r} is not valid for {slot!r} capability."
        return _finalize_probe_response(
            slot, sem._ProbeOutcome(ok=False, error=msg), started_at=t0, secrets=(inline_raw,)
        )

    if allow_private_endpoints is None:
        _, eff_priv = await registry.resolve_probe_context(slot, project_id=project_id)
    else:
        req_priv = ca.require_bool(allow_private_endpoints, "allow_private_endpoints")
        if req_priv:
            _, ctx_priv = await registry.resolve_probe_context(slot, project_id=project_id)
            eff_priv = req_priv and ctx_priv
        else:
            eff_priv = False

    resolved_key: str | None = None
    eff_url: str | None = draft_binding.base_url
    if draft_binding.backend in ("systemone_http", "gemini") and eff_url is None:
        eff_url = cm.default_classifier_base_url(cm.ClassifierBackendKind(draft_binding.backend))

    if draft_binding.backend not in _NON_HTTP_BACKENDS:
        try:
            valid_url = cm.validate_model_endpoint_url(eff_url, allow_private=eff_priv)
        except ValueError as exc:
            return _finalize_probe_response(
                slot,
                sem._ProbeOutcome(ok=False, error=str(exc)),
                started_at=t0,
                secrets=(inline_raw,),
            )
        if valid_url is not None:
            resolved_key = await registry.resolve_probe_secret(
                slot, inline_key=inline_api_key, target_url=valid_url, project_id=project_id
            )
            draft_binding = draft_binding.model_copy(update={"base_url": valid_url})

    secrets = (inline_raw, resolved_key)
    try:
        outcome = await _dispatch_slot_probe(
            slot,
            draft_binding,
            resolved_key,
            eff_priv,
            query=query,
            documents=documents,
            choices=choices,
            http_client=http_client,
        )
    except Exception as exc:
        outcome = sem._ProbeOutcome(
            ok=False, error=f"Connection probe failed ({type(exc).__name__})."
        )
    return _finalize_probe_response(slot, outcome, started_at=t0, secrets=secrets)


async def test_model_connection(
    repository: SQLiteRepository,
    secret_store: AsyncSecretStore | None,
    principal: UserPrincipal,
    request: md.ModelConnectionTestRequest,
    *,
    allow_private_endpoints: bool = True,
    http_client: httpx.AsyncClient | None = None,
) -> md.ModelConnectionTestResponse:
    """Authorize caller, build draft binding over saved config, and run capability probe."""
    allow_priv = ca.require_bool(allow_private_endpoints, "allow_private_endpoints")
    if request.project_id is None:
        await ca.require_system_write(repository, principal)
    else:
        perms: tuple[PermissionAction, ...] = (
            (PermissionAction.SETTINGS_WRITE, PermissionAction.CREDENTIALS_MANAGE_PRIVATE)
            if request.api_key is not None
            else (PermissionAction.SETTINGS_WRITE,)
        )
        await ss.SettingsService(repository).get_project_settings_document(
            principal, request.project_id, permissions=perms
        )

    registry = reg.ModelRegistryService(
        repository, secret_store, allow_private_endpoints=allow_priv
    )
    saved, eff_priv = await registry.resolve_probe_context(
        request.capability, project_id=request.project_id
    )
    draft = sem._merge_draft_binding(request.capability, saved, request)
    return await test_connection(
        registry,
        request.capability,
        draft,
        inline_api_key=request.api_key,
        project_id=request.project_id,
        allow_private_endpoints=eff_priv,
        query=request.query,
        documents=request.documents,
        choices=request.choices,
        http_client=http_client,
    )


__all__ = [
    "test_connection",
    "test_model_connection",
]
