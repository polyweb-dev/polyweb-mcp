"""OpenRouter TypeSafe Jev 1.14 Decisions API mock endpoint.

Serves ``POST /openrouter/api/alpha/decisions`` (and ``Host: openrouter.ai``
``POST /api/alpha/decisions``) via JSONL replay with deterministic fallback.
"""

from __future__ import annotations

import hmac
import json
import math
import os
import re
import secrets
import string
import time
from collections.abc import Iterable, Mapping
from functools import partial
from typing import Any, Final, Literal, NamedTuple, TypeGuard

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse

from polyweb_provider_mock import content
from polyweb_provider_mock.corpus import JsonlReplayCorpusLoader, ReplayCorpusLoader
from polyweb_provider_mock.providers.base import bearer_token

__all__ = [
    "GEMINI_HOST",
    "OPENROUTER_HOST",
    "PROVIDER_NAME",
    "RESOLVED_MODEL",
    "SUPPORTED_MODELS",
    "build_gemini_app",
    "build_openrouter_jev_app",
]

GEMINI_HOST: Final = "generativelanguage.googleapis.com"
_GEMINI_KEY_ENV: Final = "POLYWEB_MOCK_GEMINI_API_KEY"
OPENROUTER_HOST: Final = "openrouter.ai"
RESOLVED_MODEL: Final = "typesafe/jev-1.14-20261014"
PROVIDER_NAME: Final = "TypeSafe"
SUPPORTED_MODELS: Final[frozenset[str]] = frozenset(
    {"typesafe/jev-1.14", "typesafe/jev-1.14.0", "~typesafe/jev-latest", RESOLVED_MODEL}
)
_OPENROUTER_KEY_ENV: Final = "POLYWEB_MOCK_OPENROUTER_API_KEY"
_ALNUM: Final = string.ascii_letters + string.digits
_COST_PER_INPUT_TOKEN: Final = 4.2e-8
_REPLAY_TARGETS: Final = (("systemone-jev", "classify"), ("openrouter", "decisions"))
_DEFAULT_EMBED_DIMS: Final[dict[str, int]] = {
    "baai/bge-m3": 1024,
    "openai/text-embedding-3-small": 1536,
}
_FALLBACK_EMBED_DIMS: Final = 512
_MAX_EMBED_DIMS: Final = 16_384
_DEFAULT_RERANK_MODEL: Final = "mongodb/rerank-3-lite"
_TOKEN_RE: Final = re.compile(r"[a-z0-9]+")
_USAGE_KEYS: Final = ("input_tokens", "output_tokens", "cost", "is_byok")
_COST_KEYS: Final = (
    "upstream_inference_cost",
    "upstream_inference_prompt_cost",
    "upstream_inference_completions_cost",
)

_PII_RE: Final = re.compile(
    r"(?i)(?:sk-[a-z0-9_-]{3,}|\bssn\b|\b\d{3}-\d{2}-\d{4}\b|\bapi[_ -]?key\b|\bpassword\b|"
    r"\bbearer\s|\bprivate[_ -]?key\b|\b(?:ghp|gho|xoxb|xoxp|tvly)-[a-z0-9_-]{3,}|"
    r"\bpatient record\b|\bdob\b)"
)
_FINANCE_RE: Final = re.compile(
    r"(?i)(?:stock price|exchange rate|finance\.yahoo\.com|/quote/|"
    r"\bbtc\b|\beth\b|\bcrypto\b|\bforex\b|\bnasdaq\b|\bmarket price\b)"
)
_REALTIME_RE: Final = re.compile(
    r"(?i)(?:stock price|exchange rate|flight status|right now|finance\.yahoo\.com|/quote/|"
    r"\blive\b|\btoday\b|\btonight\b|\bweather\b|\bscore\b|\bearthquake\b|\btraffic\b|\bbreaking\b)"
)
_DYNAMIC_RE: Final = re.compile(
    r"(?i)(?:this week|release notes|release version|tech releases|\bpricing\b|\bcve\b|"
    r"\bvulnerability\b|\bpopular\b|\blatest\b|\bpolls\b|\b2026\b|\btrending\b)"
)
_SEMI_STATIC_RE: Final = re.compile(
    r"(?i)(?:docs\.python\.org|\bdocs\b|\bdocumentation\b|\btutorial\b|\bguide\b|"
    r"\bspecification\b|\basyncio\b|\bfastapi\b|\bqdrant\b|\breact\b|"
    r"\bpostgresql\b|\bdocker\b|\bsqlite\b|\bcompiler\b)"
)
_MID_TIERS: Final = (
    (_DYNAMIC_RE, "dynamic", 90, "tech_news_pricing", 0.80),
    (_SEMI_STATIC_RE, "semi_static", 94, "documentation", 0.93),
)

_MOCK_EMBEDDING_CATALOG: Final[tuple[dict[str, Any], ...]] = (
    {
        "id": "openai/text-embedding-3-small",
        "name": "OpenAI: Text Embedding 3 Small",
        "description": "Compact OpenAI embedding model",
        "context_length": 8191,
        "dimensions": 1536,
        "pricing": {"prompt": "0.00000002", "completion": "0"},
        "architecture": {"input_modalities": ["text"], "output_modalities": ["embeddings"]},
    },
    {
        "id": "baai/bge-m3",
        "name": "BAAI: BGE-M3",
        "description": "Multilingual dense embedding model",
        "context_length": 8192,
        "dimensions": 1024,
        "pricing": {"prompt": "0.00000001", "completion": "0"},
        "architecture": {"input_modalities": ["text"], "output_modalities": ["embeddings"]},
    },
)
_MOCK_RERANK_CATALOG: Final[tuple[dict[str, Any], ...]] = (
    {
        "id": "mongodb/rerank-3-lite",
        "name": "MongoDB: Rerank 3 Lite",
        "description": "Fast cross-encoder reranking model",
        "context_length": 4096,
        "pricing": {"prompt": "0.00000002", "completion": "0"},
        "architecture": {"input_modalities": ["text"], "output_modalities": ["rerank"]},
    },
    {
        "id": "cohere/rerank-v3.5",
        "name": "Cohere: Rerank v3.5",
        "description": "Multilingual neural reranker",
        "context_length": 4096,
        "pricing": {"prompt": "0.00000005", "completion": "0"},
        "architecture": {"input_modalities": ["text"], "output_modalities": ["rerank"]},
    },
)
_MOCK_MODELS_CATALOG: Final[tuple[dict[str, Any], ...]] = (
    {
        "id": "typesafe/jev-1.14",
        "name": "TypeSafe: Jev 1.14 (Decisions)",
        "description": "System One decisions and volatility classifier",
        "context_length": 16384,
        "pricing": {"prompt": "0.000000042", "completion": "0"},
        "architecture": {"input_modalities": ["text"], "output_modalities": ["decisions"]},
    },
    {
        "id": "openai/gpt-4o-mini",
        "name": "OpenAI: GPT-4o Mini",
        "description": "Fast general-purpose language model",
        "context_length": 128000,
        "pricing": {"prompt": "0.00000015", "completion": "0.0000006"},
        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
    },
    {
        "id": "anthropic/claude-3.5-haiku",
        "name": "Anthropic: Claude 3.5 Haiku",
        "description": "Low-latency reasoning and synthesis model",
        "context_length": 200000,
        "pricing": {"prompt": "0.0000008", "completion": "0.000004"},
        "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
    },
)


class _QuestionSpec(NamedTuple):
    kind: Literal["choice", "noul"]
    criteria: tuple[str, ...] = ()


class _ParsedRequest(NamedTuple):
    lookup_key: str
    text: str
    questions: dict[str, _QuestionSpec]


class _Classification(NamedTuple):
    volatility: str
    volatility_bp: int
    sub_category: str
    sub_category_bp: int
    cacheable: float


def _is_number(value: object, *, high: float = math.inf) -> TypeGuard[int | float]:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    return math.isfinite(value) and 0.0 <= value <= high


def _error_response(status: int, message: str, *, client_origin: bool = True) -> JSONResponse:
    headers = {"x-openrouter-error-origin": "client"} if client_origin else {}
    return JSONResponse({"error": {"message": message, "code": status}}, status, headers=headers)


def _zod_error(path: list[str], message: str) -> JSONResponse:
    body = json.dumps([{"code": "custom", "path": path, "message": message}], indent=2)
    return _error_response(400, body)


def _check_auth(request: Request, expected_token: str | None) -> JSONResponse | None:
    token = bearer_token(request)
    if token is None:
        return _error_response(401, "Missing Authentication header", client_origin=False)
    configured = (expected_token or os.environ.get(_OPENROUTER_KEY_ENV, "")).strip() or None
    if configured is not None and not hmac.compare_digest(
        token.encode("utf-8"), configured.encode("utf-8")
    ):
        return _error_response(401, "Invalid Authentication header", client_origin=False)
    return None


def _clean_strs(values: Iterable[object]) -> list[str]:
    return [s for v in values if isinstance(v, str) and (s := v.strip())]


def _extract_state(state: object) -> tuple[str, str] | None:
    if isinstance(state, str):
        return (s, s) if (s := state.strip()) else None
    if not isinstance(state, Mapping):
        return None
    primary = _clean_strs((state.get("url"), state.get("query")))
    text = " ".join(_clean_strs(v for k, v in state.items() if k != "operation"))
    return (primary[0] if primary else text), text


def _parse_question(name: str, spec: object) -> _QuestionSpec | JSONResponse:
    if not isinstance(spec, Mapping):
        return _zod_error(["questions", name], "Question spec must be an object")
    kind = spec.get("type")
    if kind == "noul":
        return _QuestionSpec("noul")
    if kind != "choice":
        return _zod_error(["questions", name, "type"], "Question type must be 'choice' or 'noul'")
    raw = spec.get("criteria")
    criteria = tuple(dict.fromkeys(_clean_strs(raw))) if isinstance(raw, (Mapping, list)) else ()
    if not criteria:
        return _zod_error(["questions", name, "criteria"], "At least one criterion is required")
    return _QuestionSpec("choice", criteria)


def _validate_model(model: object) -> JSONResponse | None:
    name = model.strip() if isinstance(model, str) else ""
    if not name:
        return _error_response(400, "model is required")
    if name not in SUPPORTED_MODELS:
        return _error_response(400, f"{name} is not a valid model ID")
    return None


def _parse_request(payload: object) -> _ParsedRequest | JSONResponse:
    if not isinstance(payload, Mapping):
        return _error_response(400, "Request body must be a JSON object")
    if (model_err := _validate_model(payload.get("model"))) is not None:
        return model_err
    raw_questions = payload.get("questions")
    if not isinstance(raw_questions, Mapping) or not raw_questions:
        return _zod_error(["questions"], "At least one question is required")
    extracted = _extract_state(payload.get("state"))
    if extracted is None:
        return _zod_error(["state"], "State must be an object or non-empty string")
    parsed: dict[str, _QuestionSpec] = {}
    for name, raw_spec in raw_questions.items():
        spec = _parse_question(str(name), raw_spec)
        if isinstance(spec, JSONResponse):
            return spec
        parsed[str(name)] = spec
    return _ParsedRequest(extracted[0], extracted[1], parsed)


def _choice_answer(criteria: tuple[str, ...], chosen: str, top_bp: int) -> dict[str, Any]:
    k = len(criteria)
    if k == 1:
        probs, conf = {chosen: 1.0}, 1.0
    else:
        others = [key for key in criteria if key != chosen]
        base, extra = divmod(100 - top_bp, k - 1)
        alloc = {chosen: top_bp, **{key: base + (idx < extra) for idx, key in enumerate(others)}}
        probs = {key: round(alloc[key] / 100.0, 2) for key in criteria}
        conf = round((max(probs.values()) - 1.0 / k) / (1.0 - 1.0 / k), 2)
    return {"type": "choice", "choice": chosen, "probabilities": probs, "confidence": conf}


def _classify_text(text: str) -> _Classification:
    if _REALTIME_RE.search(text):
        sub = "finance_markets" if _FINANCE_RE.search(text) else "weather_events"
        vol, vol_bp, cacheable = "realtime", 98, 0.45
    else:
        vol, vol_bp, sub, cacheable = "evergreen", 96, "encyclopedic", 0.95
        for pattern, tier, bp, category, noul in _MID_TIERS:
            if pattern.search(text):
                vol, vol_bp, sub, cacheable = tier, bp, category, noul
                break
    if _PII_RE.search(text):
        return _Classification(vol, vol_bp, "sensitive_or_pii", 98, 0.04)
    return _Classification(vol, vol_bp, sub, 96, cacheable)


def _answer_question(
    name: str, spec: _QuestionSpec, text: str, cls: _Classification
) -> dict[str, Any]:
    if spec.kind == "noul":
        rng_val = round(0.1 + content.rng("openrouter_jev", name, text).random() * 0.8, 2)
        return {"type": "noul", "noul": cls.cacheable if "cache" in name.lower() else rng_val}
    if cls.volatility in spec.criteria:
        return _choice_answer(spec.criteria, cls.volatility, cls.volatility_bp)
    if cls.sub_category in spec.criteria:
        return _choice_answer(spec.criteria, cls.sub_category, cls.sub_category_bp)
    gen = content.rng("openrouter_jev", name, text)
    return _choice_answer(spec.criteria, gen.choice(spec.criteria), gen.randint(76, 94))


def _valid_choice(ans: Mapping[str, Any], criteria: tuple[str, ...]) -> dict[str, Any] | None:
    choice, probs, conf = ans.get("choice"), ans.get("probabilities"), ans.get("confidence")
    if not (isinstance(choice, str) and choice in criteria and isinstance(probs, Mapping)):
        return None
    if set(probs) != set(criteria) or not _is_number(conf, high=1.0):
        return None
    if not all(_is_number(v, high=1.0) for v in probs.values()):
        return None
    return {"type": "choice", "choice": choice, "probabilities": dict(probs), "confidence": conf}


def _valid_answer(ans: object, spec: _QuestionSpec) -> dict[str, Any] | None:
    if not isinstance(ans, Mapping) or ans.get("type") != spec.kind:
        return None
    if spec.kind == "choice":
        return _valid_choice(ans, spec.criteria)
    val = ans.get("noul")
    if "confidence" in ans or not _is_number(val, high=1.0):
        return None
    return {"type": "noul", "noul": val}


def _valid_usage(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping) or not isinstance(details := raw.get("cost_details"), Mapping):
        return None
    costs = (raw.get("cost"), *(details.get(k) for k in _COST_KEYS))
    tokens = (raw.get("input_tokens"), raw.get("output_tokens"))
    if not (isinstance(raw.get("is_byok"), bool) and all(_is_number(c) for c in costs)):
        return None
    if not all(isinstance(t, int) and _is_number(t) for t in tokens):
        return None
    cd = dict(zip(_COST_KEYS, costs[1:], strict=True))
    return {**{k: raw[k] for k in _USAGE_KEYS}, "cost_details": cd}


def _find_replay(
    loader: ReplayCorpusLoader, req: _ParsedRequest
) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    if not req.lookup_key:
        return None
    for provider, operation in _REPLAY_TARGETS:
        record = loader.find_match(provider, operation, req.lookup_key)
        if record is None or record.status_code != 200 or not isinstance(record.payload, Mapping):
            continue
        rec_ans = record.payload.get("answers")
        if not isinstance(rec_ans, Mapping):
            continue
        ans = {n: v for n, s in req.questions.items() if (v := _valid_answer(rec_ans.get(n), s))}
        if len(ans) == len(req.questions):
            return ans, _valid_usage(record.payload.get("usage"))
    return None


def _build_usage(raw_body_len: int, answer_count: int) -> dict[str, Any]:
    tokens = max(1, raw_body_len // 4 + 350)
    cost = round(tokens * _COST_PER_INPUT_TOKEN, 9)
    cd = dict(zip(_COST_KEYS, (cost, cost, 0), strict=True))
    vals = (tokens, 45 * answer_count + 6, cost, False)
    return {**dict(zip(_USAGE_KEYS, vals, strict=True)), "cost_details": cd}


def _evaluate(
    req: _ParsedRequest, raw_len: int, loader: ReplayCorpusLoader
) -> tuple[dict[str, Any], dict[str, Any]]:
    if (replayed := _find_replay(loader, req)) is not None:
        return replayed[0], replayed[1] or _build_usage(raw_len, len(replayed[0]))
    cls = _classify_text(req.text)
    answers = {n: _answer_question(n, s, req.text, cls) for n, s in req.questions.items()}
    return answers, _build_usage(raw_len, len(answers))


def _gen_id(prefix: str) -> str:
    return f"{prefix}-{int(time.time())}-{''.join(secrets.choice(_ALNUM) for _ in range(20))}"


def _is_finite_real(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _parse_pos_int(raw: object, *, high: int, label: str) -> int | JSONResponse:
    if isinstance(raw, bool) or not isinstance(raw, int) or not (1 <= raw <= high):
        return _error_response(400, f"{label} must be an integer between 1 and {high}")
    return raw


def _iter_replays(
    loader: ReplayCorpusLoader, op: str, keys: Iterable[str]
) -> Iterable[Mapping[str, Any]]:
    for key in keys:
        rec = loader.find_match("openrouter", op, key)
        if rec is not None and rec.status_code == 200 and isinstance(rec.payload, Mapping):
            yield rec.payload


def _v1_envelope(
    prefix: str, meta: Mapping[str, Any] | None, model: str, usage: dict[str, Any], **extra: Any
) -> dict[str, Any]:
    raw_m, raw_p = (meta.get("model"), meta.get("provider")) if meta else (None, None)
    return {
        "id": _gen_id(prefix),
        **extra,
        "model": raw_m if isinstance(raw_m, str) and raw_m else model,
        "provider": raw_p if isinstance(raw_p, str) and raw_p else "OpenRouterMock",
        "usage": usage,
    }


def _parse_embed_request(payload: object) -> tuple[str, list[str], int] | JSONResponse:
    if not isinstance(payload, Mapping):
        return _error_response(400, "Request body must be a JSON object")
    raw_m: object = payload.get("model")
    if not isinstance(raw_m, str) or not (model := raw_m.strip()):
        return _error_response(400, "model is required")
    raw_in: object = payload.get("input")
    texts: list[str]
    if isinstance(raw_in, str) and raw_in.strip():
        texts = [raw_in]
    elif (
        isinstance(raw_in, list)
        and raw_in
        and all(isinstance(v, str) and v.strip() for v in raw_in)
    ):
        texts = [str(v) for v in raw_in]
    else:
        return _error_response(400, "input must be a non-empty string or list of strings")
    raw_d: object = payload.get("dimensions")
    dims = (
        _DEFAULT_EMBED_DIMS.get(model.lower(), _FALLBACK_EMBED_DIMS)
        if raw_d is None
        else _parse_pos_int(raw_d, high=_MAX_EMBED_DIMS, label="dimensions")
    )
    return dims if isinstance(dims, JSONResponse) else (model, texts, dims)


def _deterministic_embedding(model: str, text: str, dims: int) -> list[float]:
    gen = content.rng("openrouter_embed", model.lower(), dims, content.normalize_query(text))
    raw = [gen.gauss(0.0, 1.0) for _ in range(dims)]
    norm = math.sqrt(sum(v * v for v in raw))
    return [1.0] + [0.0] * (dims - 1) if norm == 0.0 else [v / norm for v in raw]


def _replay_embedding(
    loader: ReplayCorpusLoader, model: str, text: str, dims: int
) -> tuple[list[float], Mapping[str, Any]] | None:
    keys = (f"{model}|{dims}|{text}", f"{dims}|{text}", text)
    for body in _iter_replays(loader, "embeddings", keys):
        data = body.get("data")
        if isinstance(data, list) and len(data) == 1 and isinstance(data[0], Mapping):
            vec = data[0].get("embedding")
            if isinstance(vec, list) and len(vec) == dims and all(_is_finite_real(x) for x in vec):
                return [float(x) for x in vec], body
    return None


def _safe_usage(raw: object, default: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return default
    try:
        copied = json.loads(json.dumps(dict(raw), allow_nan=False))
    except (TypeError, ValueError):
        return default
    return copied if isinstance(copied, dict) else default


def _build_embeddings_body(
    model: str, texts: list[str], dims: int, loader: ReplayCorpusLoader
) -> dict[str, Any]:
    vectors, meta = [], None
    for text in texts:
        hit = _replay_embedding(loader, model, text, dims)
        vectors.append(hit[0] if hit else _deterministic_embedding(model, text, dims))
        meta = meta or (hit[1] if hit else None)
    tok = sum(max(1, len(t) // 4) for t in texts)
    raw_u = meta.get("usage") if meta and len(texts) == 1 else None
    usage = _safe_usage(
        raw_u,
        {"prompt_tokens": tok, "total_tokens": tok, "cost": round(tok * 1e-8, 9), "is_byok": False},
    )
    data = [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)]
    return _v1_envelope("gen-emb", meta, model, usage, object="list", data=data)


def _extract_doc_text(item: object) -> str | None:
    if isinstance(item, str) and item.strip():
        return item
    if isinstance(item, Mapping) and isinstance(t := item.get("text"), str) and t.strip():
        return t
    return None


def _parse_rerank_request(payload: object) -> tuple[str, str, list[str], int] | JSONResponse:
    if not isinstance(payload, Mapping):
        return _error_response(400, "Request body must be a JSON object")
    raw_m: object = payload.get("model")
    model = (
        _DEFAULT_RERANK_MODEL
        if raw_m is None
        else (raw_m.strip() if isinstance(raw_m, str) else "")
    )
    if not model:
        return _error_response(400, "model must be a non-empty string")
    raw_q: object = payload.get("query")
    raw_docs: object = payload.get("documents")
    if not isinstance(raw_q, str) or not raw_q.strip():
        return _error_response(400, "query must be a non-empty string")
    if not isinstance(raw_docs, list) or not raw_docs:
        return _error_response(400, "documents must be a non-empty list")
    docs = [t for item in raw_docs if (t := _extract_doc_text(item)) is not None]
    if len(docs) != len(raw_docs):
        return _error_response(400, "each document must be a non-empty string or {text} object")
    raw_n: object = (
        payload.get("top_n") if payload.get("top_n") is not None else payload.get("topN")
    )
    top_n = len(docs) if raw_n is None else _parse_pos_int(raw_n, high=10_000, label="top_n")
    return top_n if isinstance(top_n, JSONResponse) else (model, raw_q, docs, min(top_n, len(docs)))


def _lexical_rerank_score(query: str, document: str) -> float:
    qn, dn = content.normalize_query(query), content.normalize_query(document)
    if qn == dn:
        return 0.98
    qt, dt = set(_TOKEN_RE.findall(qn)), set(_TOKEN_RE.findall(dn))
    dice = (2.0 * len(qt & dt)) / (len(qt) + len(dt)) if qt and dt else 0.0
    return round(min(0.98, max(0.02, 0.05 + 0.90 * dice)), 4)


def _parse_replay_rerank_items(raw: object, count: int) -> list[tuple[int, float]] | None:
    if not isinstance(raw, list) or len(raw) != count:
        return None
    parsed: dict[int, float] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            return None
        idx, sc = item.get("index"), item.get("relevance_score")
        if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < count):
            return None
        if idx in parsed or not _is_number(sc, high=1.0):
            return None
        parsed[idx] = float(sc)
    return list(parsed.items())


def _replay_rerank(
    loader: ReplayCorpusLoader, model: str, query: str, docs: list[str]
) -> tuple[list[tuple[int, float]], Mapping[str, Any]] | None:
    joined = "||".join(docs)
    keys = (f"{model}|{query}|{joined}", f"{query}|{joined}", query)
    for body in _iter_replays(loader, "rerank", keys):
        if (items := _parse_replay_rerank_items(body.get("results"), len(docs))) is not None:
            return items, body
    return None


def _build_rerank_body(
    model: str, query: str, docs: list[str], top_n: int, loader: ReplayCorpusLoader
) -> dict[str, Any]:
    hit = _replay_rerank(loader, model, query, docs)
    scored, meta = hit or ([(i, _lexical_rerank_score(query, d)) for i, d in enumerate(docs)], None)
    results = [
        {"index": i, "relevance_score": sc, "document": {"text": docs[i]}}
        for i, sc in sorted(scored, key=lambda p: (-p[1], p[0]))[:top_n]
    ]
    tok = max(1, (len(query) + sum(len(d) for d in docs)) // 4)
    raw_u = meta.get("usage") if meta else None
    usage = _safe_usage(raw_u, {"total_tokens": tok, "cost": round(tok * 2e-8, 9)})
    return _v1_envelope("gen-rrk", meta, model, usage, results=results)


def _make_v1_route(
    parser: Any, builder: Any, corpus: Any, api_key: str | None, auth: Any = None
) -> Any:
    async def _handler(request: Request) -> JSONResponse:
        if isinstance(
            err := auth(request) if auth else _check_auth(request, api_key), JSONResponse
        ):
            return err
        try:
            payload = json.loads(await request.body() or b"null")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _error_response(400, "Invalid JSON request body")
        if isinstance(parsed := parser(payload), JSONResponse):
            return parsed
        body = builder(*parsed, corpus if corpus is not None else JsonlReplayCorpusLoader())
        return JSONResponse(body, 200, headers={"X-Generation-Id": body["id"]})

    return _handler


def _check_optional_auth(request: Request, expected_token: str | None) -> JSONResponse | None:
    if request.headers.get("authorization") is None:
        return None
    return _check_auth(request, expected_token)


def _item_modalities(item: Mapping[str, Any]) -> set[str]:
    arch = item.get("architecture")
    mods = arch.get("output_modalities", ()) if isinstance(arch, Mapping) else ()
    return {str(m).lower() for m in mods}


def _filter_catalog_by_modalities(
    items: tuple[dict[str, Any], ...], raw_modalities: str | None
) -> list[dict[str, Any]]:
    wanted = {p.strip().lower() for p in (raw_modalities or "").split(",") if p.strip()}
    if not wanted:
        return [dict(item) for item in items]
    return [dict(item) for item in items if wanted <= _item_modalities(item)]


def _make_catalog_route(
    items: tuple[dict[str, Any], ...], api_key: str | None, *, filter_modalities: bool = False
) -> Any:
    async def _handler(request: Request) -> JSONResponse:
        if (auth_err := _check_optional_auth(request, api_key)) is not None:
            return auth_err
        raw_mod = request.query_params.get("output_modalities") if filter_modalities else None
        data = _filter_catalog_by_modalities(items, raw_mod)
        return JSONResponse({"data": data}, 200)

    return _handler


def _parse_chat_request(payload: object) -> tuple[str, list[Any]] | JSONResponse:
    if not isinstance(payload, Mapping):
        return _error_response(400, "Request body must be a JSON object")
    raw_m: object = payload.get("model")
    if not isinstance(raw_m, str) or not (model := raw_m.strip()):
        return _error_response(400, "model is required")
    msgs: object = payload.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return _error_response(400, "messages must be a non-empty list")
    return model, msgs


def _build_chat_body(model: str, msgs: list[Any], _loader: ReplayCorpusLoader) -> dict[str, Any]:
    tok = max(1, len(json.dumps(msgs)) // 4)
    usage = {"prompt_tokens": tok, "completion_tokens": 1, "total_tokens": tok + 1}
    choices = [
        {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
    ]
    return _v1_envelope("gen-chat", None, model, usage, object="chat.completion", choices=choices)


def build_openrouter_jev_app(
    *, corpus: ReplayCorpusLoader | None = None, api_key: str | None = None
) -> FastAPI:
    """Return the ASGI app serving OpenRouter TypeSafe Jev 1.14 decisions."""

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    async def decisions(request: Request) -> JSONResponse:
        if (auth_err := _check_auth(request, api_key)) is not None:
            return auth_err
        raw_body = await request.body()
        try:
            payload = json.loads(raw_body or b"null")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _error_response(400, "Invalid JSON request body")
        parsed = _parse_request(payload)
        if isinstance(parsed, JSONResponse):
            return parsed
        loader = corpus if corpus is not None else JsonlReplayCorpusLoader()
        answers, usage = _evaluate(parsed, len(raw_body), loader)
        gen_id = _gen_id("gen-dec")
        body = {
            "answers": answers,
            "id": gen_id,
            "model": RESOLVED_MODEL,
            "provider": PROVIDER_NAME,
            "usage": usage,
        }
        return JSONResponse(
            body, 200, headers={"X-Generation-Id": gen_id, "X-Provider-Name": PROVIDER_NAME}
        )

    for path in ("/openrouter/api/alpha/decisions", "/api/alpha/decisions"):
        app.add_api_route(path, decisions, methods=["POST"], include_in_schema=False)
    for suffix, parser, builder in (
        ("/api/v1/embeddings", _parse_embed_request, _build_embeddings_body),
        ("/api/v1/rerank", _parse_rerank_request, _build_rerank_body),
        ("/api/v1/chat/completions", _parse_chat_request, _build_chat_body),
    ):
        handler = _make_v1_route(parser, builder, corpus, api_key)
        for prefix in ("/openrouter", ""):
            app.add_api_route(
                f"{prefix}{suffix}", handler, methods=["POST"], include_in_schema=False
            )
    for suffix, catalog, filt in (
        ("/api/v1/embeddings/models", _MOCK_EMBEDDING_CATALOG, False),
        ("/api/v1/rerank/models", _MOCK_RERANK_CATALOG, False),
        ("/api/v1/models", _MOCK_MODELS_CATALOG, True),
    ):
        cat_handler = _make_catalog_route(catalog, api_key, filter_modalities=filt)
        for prefix in ("/openrouter", ""):
            app.add_api_route(
                f"{prefix}{suffix}", cat_handler, methods=["GET"], include_in_schema=False
            )
    return app


_GS: Final = (
    ("gemini-2.5-flash", "Gemini 2.5 Flash", 1_048_576, "generateContent"),
    ("gemini-2.5-flash-lite", "Gemini 2.5 Flash-Lite", 1_048_576, "generateContent"),
    ("text-embedding-004", "Text Embedding 004", 2048, "embedContent"),
)
_GK: Final = ("name", "displayName", "inputTokenLimit", "supportedGenerationMethods")
_G_MODELS: Final = [dict(zip(_GK, (f"models/{i}", d, n, [m]), strict=True)) for i, d, n, m in _GS]
_G_OAI: Final = [{"id": i, "object": "model"} for i, *_ in _GS]


def _gemini_body(model: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    if not isinstance(contents := payload.get("contents"), list):
        return None
    parts = [p for c in contents if isinstance(c, Mapping) for p in (c.get("parts") or ())]
    raw_t = [p.get("text") for p in parts if isinstance(p, Mapping)]
    if not (text := " ".join(t.strip() for t in raw_t if isinstance(t, str) and t.strip())):
        return None
    try:
        if isinstance(obj := json.loads(text), Mapping) and (ext := _extract_state(obj)):
            text = ext[1]
    except ValueError:
        pass
    cls, cur = _classify_text(text), payload
    for key in ("generationConfig", "responseSchema", "properties", "choice", "enum"):
        cur = cur.get(key) if isinstance(cur, Mapping) else None
    if choices := (_clean_strs(cur) if isinstance(cur, list) else []):
        fb = content.rng("gemini_choice", text).choice(choices)
        chosen = next((v for v in (cls.volatility, cls.sub_category) if v in choices), fb)
        res: dict[str, Any] = {"choice": chosen, "confidence": 0.92}
    else:
        ok = cls.cacheable >= 0.5 and cls.sub_category != "sensitive_or_pii"
        res = {"volatility": cls.volatility, "cacheable": ok and cls.volatility != "realtime"}
        res.update(cacheable_score=cls.cacheable, confidence=round(cls.volatility_bp / 100, 2))
        res["sub_category"] = cls.sub_category
    cand = {"content": {"role": "model", "parts": [{"text": json.dumps(res)}]}}
    return {"candidates": [cand | {"finishReason": "STOP"}], "modelVersion": model}


def build_gemini_app(*, api_key: str | None = None) -> FastAPI:
    """Return the ASGI app serving native Gemini and OpenAI-compat ``/v1beta/openai/*`` routes."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def _auth(req: Request, bearer: bool = False) -> JSONResponse | None:
        tok = bearer_token(req) if bearer else (req.headers.get("x-goog-api-key") or "").strip()
        cfg = (api_key or os.environ.get(_GEMINI_KEY_ENV, "")).strip() or None
        if not tok or (cfg and not hmac.compare_digest(tok.encode(), cfg.encode())):
            return _error_response(401, "Invalid Gemini API key", client_origin=False)
        return None

    async def list_models(req: Request) -> JSONResponse:
        oai = req.url.path.endswith("/openai/models")
        out = {"object": "list", "data": _G_OAI} if oai else {"models": _G_MODELS}
        return _auth(req, oai) or JSONResponse(out, 200)

    async def gen(model_action: str, req: Request) -> JSONResponse:
        if (err := _auth(req)) or not model_action.endswith(":generateContent"):
            return err or _error_response(404, "Unsupported action")
        try:
            payload = json.loads(await req.body() or b"null")
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _error_response(400, "Invalid JSON body")
        model = model_action.removesuffix(":generateContent").strip()
        body = _gemini_body(model, payload) if model and isinstance(payload, Mapping) else None
        return JSONResponse(body, 200) if body else _error_response(400, "invalid request body")

    add, ba = app.add_api_route, partial(_auth, bearer=True)
    emb = _make_v1_route(_parse_embed_request, _build_embeddings_body, None, api_key, ba)
    chat = _make_v1_route(_parse_chat_request, _build_chat_body, None, api_key, ba)
    for p in ("/gemini", ""):
        add(f"{p}/v1beta/models", list_models, methods=["GET"], include_in_schema=False)
        add(f"{p}/v1beta/models/{{model_action}}", gen, methods=["POST"], include_in_schema=False)
        add(f"{p}/v1beta/openai/models", list_models, methods=["GET"], include_in_schema=False)
        add(f"{p}/v1beta/openai/embeddings", emb, methods=["POST"], include_in_schema=False)
        add(f"{p}/v1beta/openai/chat/completions", chat, methods=["POST"], include_in_schema=False)
    return app
