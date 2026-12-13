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
from typing import Any, Final, Literal, NamedTuple, TypeGuard

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import JSONResponse

from polyweb_provider_mock import content
from polyweb_provider_mock.corpus import (
    JsonlReplayCorpusLoader,
    ReplayCorpusLoader,
    ReplayCorpusRecord,
    normalize_corpus_key,
)
from polyweb_provider_mock.providers.base import bearer_token

__all__ = [
    "OPENROUTER_HOST",
    "PROVIDER_NAME",
    "RESOLVED_MODEL",
    "SUPPORTED_MODELS",
    "build_openrouter_jev_app",
]

OPENROUTER_HOST: Final = "openrouter.ai"
RESOLVED_MODEL: Final = "typesafe/jev-1.14-20261014"
PROVIDER_NAME: Final = "TypeSafe"
SUPPORTED_MODELS: Final[frozenset[str]] = frozenset(
    {"typesafe/jev-1.14", "typesafe/jev-1.14.0", "~typesafe/jev-latest", RESOLVED_MODEL}
)
_OPENROUTER_KEY_ENV: Final = "POLYWEB_MOCK_OPENROUTER_API_KEY"
_ALNUM: Final = string.ascii_letters + string.digits
_COST_PER_INPUT_TOKEN: Final = 4.2e-8
_JEV_MODEL_RE: Final = re.compile(r"^~?typesafe/jev-[A-Za-z0-9._-]+$")
_REPLAY_TARGETS: Final = (
    ("systemone-jev", "classify"),
    ("systemone-jev", "serper_intent"),
    ("openrouter", "decisions"),
)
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
_SERPER_VERTICAL_RULES: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (
        re.compile(
            r"(?i)\b(?:patent|patents|uspto|epo|wipo|prior art|patent filing|patent number|"
            r"us\d{7,}[a-z]?\d?)\b"
        ),
        "patents",
    ),
    (
        re.compile(
            r"(?i)\b(?:paper|papers|arxiv|doi|citation|citations|peer[- ]reviewed|scholar|"
            r"scholarly|academic study|research paper|journal article|preprint|meta[- ]analysis)\b"
        ),
        "scholar",
    ),
    (
        re.compile(
            r"(?i)\b(?:video|videos|youtube|watch|trailer|clip|clips|livestream|vlog|gameplay)\b"
        ),
        "videos",
    ),
    (
        re.compile(
            r"(?i)\b(?:image|images|photo|photos|picture|pictures|wallpaper|wallpapers|logo|logos|"
            r"diagram|diagrams|png|svg|jpg|infographic|screenshot)\b"
        ),
        "images",
    ),
    (
        re.compile(
            r"(?i)\b(?:buy|price|prices|deal|deals|shop|shopping|cheap|cheapest|discount|coupon|"
            r"order online|for sale|best price|amazon|under \$\d+)\b"
        ),
        "shopping",
    ),
    (
        re.compile(
            r"(?i)\b(?:directions|route|distance from|distance between|map of|coordinates|"
            r"latitude|longitude|how far is|driving time|street map)\b"
        ),
        "maps",
    ),
    (
        re.compile(
            r"(?i)\b(?:near me|nearby|restaurants? in|hotels? in|coffee shops? in|cafes? in|"
            r"bars? in|opening hours|hours of operation|local business|best restaurants?|"
            r"best hotels?)\b"
        ),
        "places",
    ),
    (
        re.compile(
            r"(?i)\b(?:news|breaking|headlines?|latest news|announcement|current events|"
            r"press release|journalism|happened today)\b"
        ),
        "news",
    ),
)
_SERPER_VERTICAL_TOP_BP: Final = 96


class _QuestionSpec(NamedTuple):
    kind: Literal["choice", "noul"]
    criteria: tuple[str, ...] = ()


class _ParsedRequest(NamedTuple):
    lookup_key: str
    text: str
    questions: dict[str, _QuestionSpec]
    model: str = RESOLVED_MODEL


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
    text = " ".join(_clean_strs(v for k, v in state.items() if k not in {"operation", "provider"}))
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


def _validate_model(model: object) -> str | JSONResponse:
    name = model.strip() if isinstance(model, str) else ""
    if not name:
        return _error_response(400, "model is required")
    if name not in SUPPORTED_MODELS and not _JEV_MODEL_RE.fullmatch(name):
        return _error_response(400, f"{name} is not a valid model ID")
    return name


def _parse_request(payload: object) -> _ParsedRequest | JSONResponse:
    if not isinstance(payload, Mapping):
        return _error_response(400, "Request body must be a JSON object")
    model = _validate_model(payload.get("model"))
    if isinstance(model, JSONResponse):
        return model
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
    return _ParsedRequest(extracted[0], extracted[1], parsed, model)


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


def _classify_search_type(text: str) -> str:
    for pattern, vertical in _SERPER_VERTICAL_RULES:
        if pattern.search(text):
            return vertical
    return "search"


def _answer_question(
    name: str, spec: _QuestionSpec, text: str, cls: _Classification
) -> dict[str, Any]:
    if spec.kind == "noul":
        rng_val = round(0.1 + content.rng("openrouter_jev", name, text).random() * 0.8, 2)
        return {"type": "noul", "noul": cls.cacheable if "cache" in name.lower() else rng_val}
    if name == "search_type":
        vertical = _classify_search_type(text)
        chosen = (
            vertical
            if vertical in spec.criteria
            else ("search" if "search" in spec.criteria else None)
        )
        if chosen is not None:
            return _choice_answer(spec.criteria, chosen, _SERPER_VERTICAL_TOP_BP)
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


def _match_record_answers(
    record: ReplayCorpusRecord | None, req: _ParsedRequest
) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    if record is None or record.status_code != 200 or not isinstance(record.payload, Mapping):
        return None
    rec_ans = record.payload.get("answers")
    if not isinstance(rec_ans, Mapping):
        return None
    ans = {n: v for n, s in req.questions.items() if (v := _valid_answer(rec_ans.get(n), s))}
    if len(ans) == len(req.questions):
        return ans, _valid_usage(record.payload.get("usage"))
    return None


def _find_replay(
    loader: ReplayCorpusLoader, req: _ParsedRequest
) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
    if not req.lookup_key:
        return None
    for provider, operation in _REPLAY_TARGETS:
        direct = loader.find_match(provider, operation, req.lookup_key)
        if (matched := _match_record_answers(direct, req)) is not None:
            return matched
        target_key = normalize_corpus_key(operation, req.lookup_key)
        if not target_key:
            continue
        for record in loader.load_records(provider, operation):
            if record.key == target_key:
                matched = _match_record_answers(record, req)
                if matched is not None:
                    return matched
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
        gen_id = f"gen-dec-{int(time.time())}-{''.join(secrets.choice(_ALNUM) for _ in range(20))}"
        resolved_model = RESOLVED_MODEL if parsed.model in SUPPORTED_MODELS else parsed.model
        body = {
            "answers": answers,
            "id": gen_id,
            "model": resolved_model,
            "provider": PROVIDER_NAME,
            "usage": usage,
        }
        return JSONResponse(
            body, 200, headers={"X-Generation-Id": gen_id, "X-Provider-Name": PROVIDER_NAME}
        )

    for path in ("/openrouter/api/alpha/decisions", "/api/alpha/decisions"):
        app.add_api_route(path, decisions, methods=["POST"], include_in_schema=False)
    return app
