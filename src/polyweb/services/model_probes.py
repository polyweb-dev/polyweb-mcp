"""Capability-aware live connection probes for Polyweb's shared Model Registry."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID

import httpx
from pydantic import SecretStr

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters.cache_embedding import build_cache_json_headers, resolve_cache_http_client
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models import cache as cm
from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.models.projects import PermissionAction
from polyweb.models.users import UserPrincipal
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin as ca
from polyweb.services import model_probes_semantic as sem
from polyweb.services import model_registry as reg
from polyweb.services import settings as ss

_DEFAULT_LLM_PROMPT: Final[str] = "Reply with ok."
_NON_HTTP_BACKENDS: Final[frozenset[str]] = frozenset(
    {"none", "fastembed", "heuristic", "systemone_mock"}
)
_DECISION_MAX_DEPTH: Final[int] = 4
_DECISION_MAX_KEYS: Final[int] = 32
_DECISION_MAX_ITEMS: Final[int] = 32
_DECISION_MAX_STR_CHARS: Final[int] = 512


def _build_llm_probe_request(
    valid_base: str,
    draft: mr.CapabilityBinding,
    headers: dict[str, str],
    timeout: httpx.Timeout,
    query: str | None,
) -> httpx.Request:
    if draft.model:
        url = sem._llm_endpoint_url(valid_base, draft.provider_preset, "/chat/completions")
        body: dict[str, object] = {
            "model": draft.model,
            "messages": [{"role": "user", "content": query or _DEFAULT_LLM_PROMPT}],
            "max_tokens": 8,
        }
        return httpx.Request(
            "POST", url, json=body, headers=headers, extensions={"timeout": timeout.as_dict()}
        )
    url = sem._llm_endpoint_url(valid_base, draft.provider_preset, "/models")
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


async def _probe_llm(
    draft: mr.CapabilityBinding,
    api_key: str | None,
    allow_priv: bool,
    *,
    query: str | None,
    http_client: httpx.AsyncClient | None,
) -> sem._ProbeOutcome:
    if draft.backend == "none":
        return sem._ProbeOutcome(ok=False, error="LLM backend is set to 'none'.")
    valid_base = (
        cm.validate_cache_endpoint_url(draft.base_url, allow_private=allow_priv)
        if draft.base_url
        else None
    )
    if valid_base is None:
        return sem._ProbeOutcome(ok=False, error="LLM base URL is required.")
    headers = build_cache_json_headers(api_key)
    client, owns_client, timeout = resolve_cache_http_client(draft.timeout_ms / 1000.0, http_client)
    try:
        req = _build_llm_probe_request(valid_base, draft, headers, timeout, query)
        resp = await client.send(req, auth=None, follow_redirects=False)
        if not (200 <= resp.status_code < 300):
            return sem._ProbeOutcome(
                ok=False, error=f"LLM endpoint returned HTTP {resp.status_code}."
            )
        parsed: object = resp.json()
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return sem._ProbeOutcome(ok=False, error=sem._format_probe_exception(exc, "LLM"))
    finally:
        if owns_client:
            await client.aclose()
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


def _scrub_text(raw: str, secrets: Sequence[str | None]) -> str:
    if not raw:
        return ""
    cleaned = reg.sanitize_model_error(raw, secrets=secrets, fallback="[REDACTED]")
    return cleaned[:_DECISION_MAX_STR_CHARS]


def _scrub_decision_mapping(
    mapping: Mapping[Any, Any], secrets: Sequence[str | None], *, depth: int
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for idx, (k, v) in enumerate(mapping.items()):
        if idx >= _DECISION_MAX_KEYS:
            break
        out[_scrub_text(str(k), secrets)] = _scrub_decision_value(v, secrets, depth=depth + 1)
    return out


def _scrub_decision_value(val: object, secrets: Sequence[str | None], *, depth: int = 0) -> Any:
    if isinstance(val, float) and not math.isfinite(val):
        return None
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        return _scrub_text(val, secrets)
    if depth >= _DECISION_MAX_DEPTH:
        return "[TRUNCATED]"
    if isinstance(val, Mapping):
        return _scrub_decision_mapping(val, secrets, depth=depth)
    if isinstance(val, (list, tuple)):
        return [
            _scrub_decision_value(item, secrets, depth=depth + 1)
            for item in val[:_DECISION_MAX_ITEMS]
        ]
    return _scrub_text(str(val), secrets)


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
        _scrub_decision_mapping(outcome.decision, secrets, depth=0)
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
    """Enforce SSRF first, resolve same-origin vault secret, and probe one capability binding."""
    t0 = time.perf_counter()
    if allow_private_endpoints is None:
        _, eff_priv = await registry.resolve_probe_context(slot, project_id=project_id)
    else:
        eff_priv = ca.require_bool(allow_private_endpoints, "allow_private_endpoints")
    inline_raw = ca.clean_secret(inline_api_key)
    resolved_key: str | None = None
    eff_url: str | None = draft_binding.base_url
    if draft_binding.backend == "systemone_http" and eff_url is None:
        eff_url = cc.DEFAULT_OPENROUTER_BASE_URL

    if draft_binding.backend not in _NON_HTTP_BACKENDS:
        try:
            valid_url = cm.validate_cache_endpoint_url(eff_url, allow_private=eff_priv)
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
