"""Semantic capability probes (embedding, rerank, decisions) and draft binding helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters.cache_embedding import build_cache_json_headers, resolve_cache_http_client
from polyweb.models import cache as cm
from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services import cache_volatility as cv
from polyweb.services import model_registry as reg

_DEFAULT_EMBED_QUERY: Final[str] = "polyweb embedding connection probe"
_DEFAULT_RERANK_QUERY: Final[str] = "what is reciprocal rank fusion"
_DEFAULT_RERANK_DOCS: Final[tuple[str, str]] = (
    "reciprocal rank fusion explanation",
    "weather forecast paris",
)
_DEFAULT_DECISION_QUERY: Final[str] = "what is reciprocal rank fusion"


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
