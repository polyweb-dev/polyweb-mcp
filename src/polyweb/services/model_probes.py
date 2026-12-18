"""Capability-aware live connection probes for Polyweb's shared Model Registry."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final
from urllib.parse import urlsplit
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
from polyweb.services import cache_volatility as cv
from polyweb.services import model_registry as reg
from polyweb.services import settings as ss

_DEFAULT_EMBED_QUERY: Final[str] = "polyweb embedding connection probe"
_DEFAULT_RERANK_QUERY: Final[str] = "what is reciprocal rank fusion"
_DEFAULT_RERANK_DOCS: Final[tuple[str, str]] = (
    "reciprocal rank fusion explanation",
    "weather forecast paris",
)
_DEFAULT_DECISION_QUERY: Final[str] = "what is reciprocal rank fusion"
_DEFAULT_LLM_PROMPT: Final[str] = "Reply with ok."
_NON_HTTP_BACKENDS: Final[frozenset[str]] = frozenset(
    {"none", "fastembed", "heuristic", "systemone_mock"}
)
_DECISION_MAX_DEPTH: Final[int] = 4
_DECISION_MAX_KEYS: Final[int] = 32
_DECISION_MAX_ITEMS: Final[int] = 32
_DECISION_MAX_STR_CHARS: Final[int] = 512


@dataclass(frozen=True, slots=True)
class _ProbeOutcome:
    ok: bool
    dimensions: int | None = None
    configured_dimensions: int | None = None
    dimension_mismatch: bool = False
    score: float | None = None
    decision: dict[str, Any] | None = None
    details: str | None = None
    error: str | None = None


def _llm_endpoint_url(base_url: str, preset: mr.ProviderPresetId, suffix: str) -> str:
    clean = base_url.rstrip("/")
    if preset == "cohere" and suffix == "/models":
        for compat in ("/compatibility/v1", "/compatibility", "/v2", "/v1"):
            if urlsplit(clean).path.endswith(compat):
                clean = clean.removesuffix(compat)
                break
        return f"{clean}/v1/models"
    if clean.endswith(suffix):
        return clean
    if preset == "openrouter" and not clean.endswith(("/api/v1", "/v1")):
        return f"{clean}/api/v1{suffix}"
    path = urlsplit(clean).path
    if path.endswith(("/v1", "/openai", "/api/v1")):
        return f"{clean}{suffix}"
    return f"{clean}/v1{suffix}"


def _resolve_draft_url(
    slot: mr.CapabilitySlot,
    base: mr.CapabilityBinding,
    req: md.ModelConnectionTestRequest,
    preset_meta: mr.ModelProviderPreset,
) -> str | None:
    default_url = preset_meta.base_url_for(slot)
    if req.base_url is not None:
        return req.base_url
    if req.provider_preset is not None and req.provider_preset != base.provider_preset:
        return default_url
    return base.base_url or default_url


def _merge_draft_binding(
    slot: mr.CapabilitySlot,
    saved: mr.CapabilityBinding | None,
    req: md.ModelConnectionTestRequest,
) -> mr.CapabilityBinding:
    base = saved or mr.CapabilityBinding()
    preset = req.provider_preset if req.provider_preset is not None else base.provider_preset
    preset_meta = mr.get_provider_preset(preset)
    mode = req.deployment_mode
    if mode is None:
        mode = (
            preset_meta.deployment_mode if req.provider_preset is not None else base.deployment_mode
        )
    backend = req.backend
    if backend is None:
        backend = (
            preset_meta.protocol_for(slot) if req.provider_preset is not None else base.backend
        )
    dims: int | None = None
    if slot == "embedding":
        dims = req.dimensions if req.dimensions is not None else base.dimensions
    return mr.CapabilityBinding(
        enabled=backend != "none",
        deployment_mode=mode,
        provider_preset=preset,
        backend=backend,
        base_url=_resolve_draft_url(slot, base, req, preset_meta),
        model=req.model if req.model is not None else base.model,
        dimensions=dims,
        timeout_ms=req.timeout_ms if req.timeout_ms is not None else base.timeout_ms,
    )


def _format_probe_exception(exc: Exception, label: str) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"{label} endpoint returned HTTP {exc.response.status_code}."
    if isinstance(exc, httpx.TimeoutException):
        return f"{label} probe timed out."
    if isinstance(exc, httpx.ConnectError):
        return f"Could not connect to {label.lower()} endpoint."
    return f"{label} probe failed ({type(exc).__name__})."


async def _probe_embedding(
    draft: mr.CapabilityBinding,
    api_key: str | None,
    allow_priv: bool,
    *,
    query: str | None,
    http_client: httpx.AsyncClient | None,
) -> _ProbeOutcome:
    if draft.backend == "none":
        return _ProbeOutcome(ok=False, error="Embedding backend is set to 'none'.")
    adapter = reg.build_embedder_from_binding(
        draft, key=api_key, priv=allow_priv, strict=False, http=http_client
    )
    if adapter is None:
        return _ProbeOutcome(ok=False, error="Embedding base URL and model are required.")
    try:
        vectors = await adapter.embed([query or _DEFAULT_EMBED_QUERY])
    except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
        return _ProbeOutcome(ok=False, error=_format_probe_exception(exc, "Embedding"))
    finally:
        await adapter.aclose()
    if not vectors or not vectors[0]:
        return _ProbeOutcome(ok=False, error="Embedding endpoint returned an empty vector.")
    detected = len(vectors[0])
    configured = draft.dimensions
    mismatch = configured is not None and detected != configured
    if mismatch:
        details = (
            f"Embedding probe succeeded (dims={detected}). "
            f"Configured dimensions ({configured}) differ from detected ({detected}); "
            "update dimensions to avoid vector mismatch."
        )
    else:
        details = f"Embedding probe succeeded (model={draft.model or 'default'}, dims={detected})."
    return _ProbeOutcome(
        ok=True,
        dimensions=detected,
        configured_dimensions=configured,
        dimension_mismatch=mismatch,
        details=details,
    )


async def _probe_rerank(
    draft: mr.CapabilityBinding,
    api_key: str | None,
    allow_priv: bool,
    *,
    query: str | None,
    documents: Sequence[str] | None,
    http_client: httpx.AsyncClient | None,
) -> _ProbeOutcome:
    if draft.backend == "none":
        return _ProbeOutcome(ok=False, error="Reranker backend is set to 'none'.")
    adapter = reg.build_reranker_from_binding(draft, key=api_key, priv=allow_priv, http=http_client)
    if adapter is None:
        return _ProbeOutcome(ok=False, error="Reranker base URL is required.")
    docs = list(documents) if documents else list(_DEFAULT_RERANK_DOCS)
    try:
        scores = await adapter.rerank(query or _DEFAULT_RERANK_QUERY, docs)
    except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
        return _ProbeOutcome(ok=False, error=_format_probe_exception(exc, "Reranker"))
    finally:
        await adapter.aclose()
    if not scores:
        return _ProbeOutcome(ok=False, error="Reranker endpoint returned no scores.")
    top = round(max(scores), 4)
    return _ProbeOutcome(
        ok=True,
        score=top,
        details=f"Rerank probe succeeded (top_score={top:.4f}, docs={len(scores)}).",
    )


def _unit_score(raw: object) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    return round(val, 4) if 0.0 <= val <= 1.0 else None


def _extract_choice_score(answers: Mapping[str, Any]) -> float | None:
    sel = answers.get("selection")
    if isinstance(sel, Mapping) and (score := _unit_score(sel.get("confidence"))) is not None:
        return score
    noul = answers.get("score")
    if isinstance(noul, Mapping):
        return _unit_score(noul.get("noul"))
    return None


async def _probe_custom_decisions(
    draft: mr.CapabilityBinding,
    api_key: str | None,
    allow_priv: bool,
    *,
    query: str,
    choices: Sequence[str],
    http_client: httpx.AsyncClient | None,
) -> _ProbeOutcome:
    base = draft.base_url or cc.DEFAULT_OPENROUTER_BASE_URL
    endpoint = cc._resolve_endpoint(base, allow_private=allow_priv)
    payload: dict[str, object] = {
        "model": draft.model or cc.DEFAULT_JEV_MODEL,
        "state": {"query": query},
        "questions": {
            "selection": {"type": "choice", "criteria": list(choices)},
            "score": {"type": "noul"},
        },
    }
    client, owns_client, timeout = resolve_cache_http_client(draft.timeout_ms / 1000.0, http_client)
    try:
        req = httpx.Request(
            "POST",
            endpoint,
            json=payload,
            headers=build_cache_json_headers(api_key),
            extensions={"timeout": timeout.as_dict()},
        )
        resp = await client.send(req, auth=None, follow_redirects=False)
        if not (200 <= resp.status_code < 300):
            return _ProbeOutcome(
                ok=False, error=f"Decisions endpoint returned HTTP {resp.status_code}."
            )
        body = resp.json()
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return _ProbeOutcome(ok=False, error=_format_probe_exception(exc, "Decisions"))
    finally:
        if owns_client:
            await client.aclose()
    if not isinstance(body, Mapping) or not isinstance(answers := body.get("answers"), Mapping):
        return _ProbeOutcome(ok=False, error="Decisions endpoint returned an unexpected payload.")
    ans_dict = dict(answers)
    sel = ans_dict.get("selection")
    chosen = sel.get("choice") if isinstance(sel, Mapping) else None
    return _ProbeOutcome(
        ok=True,
        score=_extract_choice_score(ans_dict),
        decision=ans_dict,
        details=f"Decisions probe succeeded (choice={chosen or 'ok'}).",
    )


async def _probe_systemone_decisions(
    draft: mr.CapabilityBinding,
    api_key: str | None,
    allow_priv: bool,
    *,
    probe_query: str,
    http_client: httpx.AsyncClient | None,
) -> _ProbeOutcome:
    clf = reg.build_decisions_classifier_from_binding(
        draft, key=api_key, priv=allow_priv, http=http_client
    )
    if clf is None:
        return _ProbeOutcome(ok=False, error="Decisions adapter could not be initialized.")
    try:
        res = await clf.classify(probe_query, policy=cm.EffectiveCachePolicy())
    except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
        return _ProbeOutcome(ok=False, error=_format_probe_exception(exc, "Decisions"))
    finally:
        await clf.aclose()
    c_score = res.cacheable_score if isinstance(res, cc.JevClassificationResult) else None
    model_id = res.model if isinstance(res, cc.JevClassificationResult) else draft.model
    return _ProbeOutcome(
        ok=True,
        score=round(c_score if c_score is not None else res.confidence, 4),
        decision={
            "category": res.category.value,
            "sub_category": res.sub_category,
            "cacheable": res.cacheable,
            "confidence": res.confidence,
            "cacheable_score": c_score,
            "model": model_id,
        },
        details=f"Decisions probe succeeded ({res.category.value}/{res.sub_category}).",
    )


async def _probe_decisions(
    draft: mr.CapabilityBinding,
    api_key: str | None,
    allow_priv: bool,
    *,
    query: str | None,
    choices: Sequence[str] | None,
    http_client: httpx.AsyncClient | None,
) -> _ProbeOutcome:
    if draft.backend == "none":
        return _ProbeOutcome(ok=False, error="Decisions backend is set to 'none'.")
    probe_query = query or _DEFAULT_DECISION_QUERY
    if draft.backend == "heuristic":
        res = cv.classify_query_heuristic(probe_query, policy=cm.EffectiveCachePolicy())
        return _ProbeOutcome(
            ok=True,
            score=round(res.confidence, 4),
            decision={
                "category": res.category.value,
                "sub_category": res.sub_category,
                "cacheable": res.cacheable,
                "confidence": res.confidence,
                "source": "heuristic",
            },
            details=f"Heuristic decisions probe succeeded ({res.category.value}).",
        )
    if draft.backend != "systemone_http":
        return _ProbeOutcome(
            ok=False, error=f"Decisions backend {draft.backend!r} is not supported for live probes."
        )
    if choices:
        return await _probe_custom_decisions(
            draft, api_key, allow_priv, query=probe_query, choices=choices, http_client=http_client
        )
    return await _probe_systemone_decisions(
        draft, api_key, allow_priv, probe_query=probe_query, http_client=http_client
    )


def _build_llm_probe_request(
    valid_base: str,
    draft: mr.CapabilityBinding,
    headers: dict[str, str],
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


async def _probe_llm(
    draft: mr.CapabilityBinding,
    api_key: str | None,
    allow_priv: bool,
    *,
    query: str | None,
    http_client: httpx.AsyncClient | None,
) -> _ProbeOutcome:
    if draft.backend == "none":
        return _ProbeOutcome(ok=False, error="LLM backend is set to 'none'.")
    valid_base = (
        cm.validate_cache_endpoint_url(draft.base_url, allow_private=allow_priv)
        if draft.base_url
        else None
    )
    if valid_base is None:
        return _ProbeOutcome(ok=False, error="LLM base URL is required.")
    headers = build_cache_json_headers(api_key)
    client, owns_client, timeout = resolve_cache_http_client(draft.timeout_ms / 1000.0, http_client)
    try:
        req = _build_llm_probe_request(valid_base, draft, headers, timeout, query)
        resp = await client.send(req, auth=None, follow_redirects=False)
        if not (200 <= resp.status_code < 300):
            return _ProbeOutcome(ok=False, error=f"LLM endpoint returned HTTP {resp.status_code}.")
        parsed: object = resp.json()
    except (httpx.HTTPError, OSError, ValueError) as exc:
        return _ProbeOutcome(ok=False, error=_format_probe_exception(exc, "LLM"))
    finally:
        if owns_client:
            await client.aclose()
    if (err := _validate_llm_probe_payload(parsed, has_model=bool(draft.model))) is not None:
        return _ProbeOutcome(ok=False, error=err)
    return _ProbeOutcome(ok=True, details=f"LLM probe succeeded ({draft.model or 'catalog'}).")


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
) -> _ProbeOutcome:
    if slot == "embedding":
        return await _probe_embedding(
            draft, api_key, allow_priv, query=query, http_client=http_client
        )
    if slot == "rerank":
        return await _probe_rerank(
            draft, api_key, allow_priv, query=query, documents=documents, http_client=http_client
        )
    if slot == "decisions":
        return await _probe_decisions(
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
    outcome: _ProbeOutcome,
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
                slot, _ProbeOutcome(ok=False, error=str(exc)), started_at=t0, secrets=(inline_raw,)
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
        outcome = _ProbeOutcome(ok=False, error=f"Connection probe failed ({type(exc).__name__}).")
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
    draft = _merge_draft_binding(request.capability, saved, request)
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
