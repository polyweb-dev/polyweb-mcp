"""Semantic capability probes (embedding, rerank, decisions) and draft binding helpers."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

import httpx

from polyweb.adapters import cache_classifier as cc
from polyweb.adapters.cache_embedding import build_cache_json_headers, resolve_cache_http_client
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import model_discovery as md
from polyweb.models import model_registry as mr
from polyweb.services import cache_volatility as cv
from polyweb.services import model_discovery as disc
from polyweb.services import model_registry as reg

_DEFAULT_EMBED_QUERY: Final[str] = "polyweb embedding connection probe"
_DEFAULT_RERANK_QUERY: Final[str] = "what is reciprocal rank fusion"
_DEFAULT_RERANK_DOCS: Final[tuple[str, str]] = (
    "reciprocal rank fusion explanation",
    "weather forecast paris",
)
_DEFAULT_DECISION_QUERY: Final[str] = "what is reciprocal rank fusion"
_MAX_DECISION_BODY_BYTES: Final[int] = 256 * 1024
_MAX_SCRUB_DEPTH: Final[int] = 4
_MAX_SCRUB_ITEMS: Final[int] = 32
_MAX_SCRUB_STR: Final[int] = 512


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


def scrub_probe_text(
    raw: str, secrets: Sequence[str | None], *, limit: int = _MAX_SCRUB_STR
) -> str:
    """Scrub secrets and control characters from a probe text fragment with length capping."""
    if not raw.strip():
        return ""
    cleaned = reg.sanitize_model_error(raw, secrets=secrets, fallback="[REDACTED]")
    return cleaned[:limit].rstrip() or "[REDACTED]"


def scrub_decision_value(value: object, secrets: Sequence[str | None], *, depth: int = 0) -> Any:
    """Recursively bound and scrub untrusted remote decision JSON values."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return scrub_probe_text(value, secrets)
    if depth >= _MAX_SCRUB_DEPTH:
        return "[TRUNCATED]"
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= _MAX_SCRUB_ITEMS:
                break
            sk = scrub_probe_text(str(k), secrets, limit=128) or f"k{idx}"
            out[sk] = scrub_decision_value(v, secrets, depth=depth + 1)
        return out
    if isinstance(value, list):
        return [
            scrub_decision_value(item, secrets, depth=depth + 1)
            for item in value[:_MAX_SCRUB_ITEMS]
        ]
    return scrub_probe_text(str(value), secrets)


def scrub_decision_mapping(raw: Mapping[str, Any], secrets: Sequence[str | None]) -> dict[str, Any]:
    """Return a bounded, secret-scrubbed shallow/nested decision dictionary."""
    result = scrub_decision_value(raw, secrets, depth=0)
    return result if isinstance(result, dict) else {}


def _resolve_draft_url(
    slot: mr.CapabilitySlot,
    base: mr.CapabilityBinding,
    req: md.ModelConnectionTestRequest,
    preset_meta: mr.ModelProviderPreset,
    preset_changed: bool,
) -> str | None:
    default_url = preset_meta.base_url_for(slot)
    if req.base_url is not None:
        return req.base_url
    if preset_changed:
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
    preset_changed = req.provider_preset is not None and (
        saved is None or req.provider_preset != base.provider_preset
    )
    mode = req.deployment_mode
    if mode is None:
        mode = preset_meta.deployment_mode if preset_changed else base.deployment_mode
    backend = req.backend
    if backend is None:
        backend = preset_meta.protocol_for(slot) if preset_changed else base.backend
    dims: int | None = None
    if slot == "embedding":
        dims = req.dimensions if req.dimensions is not None else base.dimensions
    keep_model = not preset_changed and backend == base.backend
    return mr.CapabilityBinding(
        enabled=backend != "none",
        deployment_mode=mode,
        provider_preset=preset,
        backend=backend,
        base_url=_resolve_draft_url(slot, base, req, preset_meta, preset_changed),
        model=req.model if req.model is not None else (base.model if keep_model else None),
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


def _scrub_error(raw: str, api_key: str | None) -> str:
    return reg.sanitize_model_error(raw, secrets=(api_key,), fallback="Connection probe failed.")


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
    if draft.backend not in mr.SLOT_ALLOWED_PROTOCOLS["embedding"]:
        return _ProbeOutcome(
            ok=False, error=f"Embedding backend {draft.backend!r} is not supported for live probes."
        )
    build_draft = (
        draft.model_copy(update={"dimensions": None}) if draft.backend == "fastembed" else draft
    )
    try:
        if draft.backend != "fastembed" and draft.base_url:
            cm.validate_model_endpoint_url(draft.base_url, allow_private=allow_priv)
        adapter = reg.build_embedder_from_binding(
            build_draft, key=api_key, priv=allow_priv, strict=False, http=http_client
        )
    except ValueError as exc:
        return _ProbeOutcome(ok=False, error=_scrub_error(str(exc), api_key))
    if adapter is None:
        msg = (
            "Embedding base URL is required."
            if draft.backend == "tei"
            else "Embedding base URL and model are required."
        )
        return _ProbeOutcome(ok=False, error=msg)
    try:
        vectors = await adapter.embed([query or _DEFAULT_EMBED_QUERY])
    except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
        if isinstance(exc, ValueError) and "empty" in str(exc).lower():
            return _ProbeOutcome(ok=False, error="Embedding endpoint returned an empty vector.")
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
    if draft.backend not in mr.SLOT_ALLOWED_PROTOCOLS["rerank"]:
        return _ProbeOutcome(
            ok=False, error=f"Reranker backend {draft.backend!r} is not supported for live probes."
        )
    try:
        if draft.base_url:
            cm.validate_model_endpoint_url(draft.base_url, allow_private=allow_priv)
        adapter = reg.build_reranker_from_binding(
            draft, key=api_key, priv=allow_priv, http=http_client
        )
    except ValueError as exc:
        return _ProbeOutcome(ok=False, error=_scrub_error(str(exc), api_key))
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
    try:
        val = float(raw)
    except OverflowError:
        return None
    if not math.isfinite(val) or not (0.0 <= val <= 1.0):
        return None
    rounded = round(val, 4)
    return 0.0 if rounded == 0.0 else rounded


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
    try:
        cm.validate_model_endpoint_url(base, allow_private=allow_priv)
        endpoint = cc._resolve_endpoint(base, allow_private=allow_priv)
        headers = {
            **build_cache_json_headers(api_key),
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
    except ValueError as exc:
        return _ProbeOutcome(ok=False, error=_scrub_error(str(exc), api_key))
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
            headers=headers,
            extensions={"timeout": timeout.as_dict()},
        )
        resp = await client.send(req, auth=None, follow_redirects=False, stream=True)
        try:
            if 300 <= resp.status_code < 400:
                msg = (
                    f"Decisions endpoint returned redirect (HTTP {resp.status_code}), "
                    "which is blocked for security."
                )
                return _ProbeOutcome(ok=False, error=msg)
            if not (200 <= resp.status_code < 300):
                return _ProbeOutcome(
                    ok=False, error=f"Decisions endpoint returned HTTP {resp.status_code}."
                )
            raw_body = await disc.read_bounded_body(resp, max_bytes=_MAX_DECISION_BODY_BYTES)
        finally:
            await resp.aclose()
        body: object = json.loads(raw_body.decode("utf-8"))
    except disc.CatalogTooLargeError:
        return _ProbeOutcome(ok=False, error="Decisions probe response exceeded size limit.")
    except (httpx.HTTPError, OSError, UnicodeDecodeError, ValueError) as exc:
        return _ProbeOutcome(ok=False, error=_format_probe_exception(exc, "Decisions"))
    finally:
        if owns_client:
            await client.aclose()
    if not isinstance(body, Mapping) or not isinstance(answers := body.get("answers"), Mapping):
        return _ProbeOutcome(ok=False, error="Decisions endpoint returned an unexpected payload.")
    score = _extract_choice_score(answers)
    scrubbed = scrub_decision_mapping(answers, (api_key,))
    sel = scrubbed.get("selection")
    chosen = sel.get("choice") if isinstance(sel, Mapping) else None
    choice_str = scrub_probe_text(str(chosen), (api_key,), limit=256) if chosen else "ok"
    details = scrub_probe_text(
        f"Decisions probe succeeded (choice={choice_str}).", (api_key,), limit=ca.MAX_DETAIL_CHARS
    )
    return _ProbeOutcome(ok=True, score=score, decision=scrubbed, details=details)


async def _probe_systemone_decisions(
    draft: mr.CapabilityBinding,
    api_key: str | None,
    allow_priv: bool,
    *,
    probe_query: str,
    http_client: httpx.AsyncClient | None,
    choices: Sequence[str] | None = None,
) -> _ProbeOutcome:
    default_url = cm.default_classifier_base_url(cm.ClassifierBackendKind(draft.backend))
    try:
        cm.validate_model_endpoint_url(draft.base_url or default_url, allow_private=allow_priv)
        clf = reg.build_decisions_classifier_from_binding(
            draft, key=api_key, priv=allow_priv, http=http_client
        )
    except ValueError as exc:
        return _ProbeOutcome(ok=False, error=_scrub_error(str(exc), api_key))
    if clf is None:
        return _ProbeOutcome(ok=False, error="Decisions adapter could not be initialized.")
    try:
        if choices and isinstance(clf, cc.GeminiDecisionsAdapter):
            chosen, conf, model = await clf.decide_choice(probe_query, choices)
            raw = {"selection": {"choice": chosen, "confidence": conf}, "model": model}
            dec = scrub_decision_mapping(raw, (api_key,))
            txt = f"Decisions probe succeeded (choice={chosen[:256]})."
            msg = scrub_probe_text(txt, (api_key,))
            return _ProbeOutcome(ok=True, score=_unit_score(conf), decision=dec, details=msg)
        res = await clf.classify(probe_query, policy=cm.EffectiveCachePolicy())
    except (httpx.HTTPError, OSError, ValueError, RuntimeError) as exc:
        return _ProbeOutcome(ok=False, error=_format_probe_exception(exc, "Decisions"))
    finally:
        await clf.aclose()
    is_remote = isinstance(res, cc.RemoteClassificationResult)
    c_score = res.cacheable_score if is_remote else None
    raw_model = res.model if is_remote else draft.model
    raw_dec = {
        "category": res.category.value,
        "sub_category": res.sub_category,
        "cacheable": res.cacheable,
        "confidence": res.confidence,
        "cacheable_score": c_score,
        "model": raw_model,
    }
    return _ProbeOutcome(
        ok=True,
        score=_unit_score(c_score if c_score is not None else res.confidence),
        decision=scrub_decision_mapping(raw_dec, (api_key,)),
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
            score=_unit_score(res.confidence),
            decision={
                "category": res.category.value,
                "sub_category": res.sub_category,
                "cacheable": res.cacheable,
                "confidence": res.confidence,
                "source": "heuristic",
            },
            details=f"Heuristic decisions probe succeeded ({res.category.value}).",
        )
    if draft.backend not in ("systemone_http", "gemini"):
        return _ProbeOutcome(
            ok=False, error=f"Decisions backend {draft.backend!r} is not supported for live probes."
        )
    if choices and draft.backend == "systemone_http":
        return await _probe_custom_decisions(
            draft, api_key, allow_priv, query=probe_query, choices=choices, http_client=http_client
        )
    kw = {"probe_query": probe_query, "http_client": http_client, "choices": choices}
    return await _probe_systemone_decisions(draft, api_key, allow_priv, **kw)


__all__ = [
    "_ProbeOutcome",
    "_format_probe_exception",
    "_merge_draft_binding",
    "_probe_decisions",
    "_probe_embedding",
    "_probe_rerank",
    "scrub_decision_mapping",
    "scrub_decision_value",
    "scrub_probe_text",
]
