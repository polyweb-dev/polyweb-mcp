"""Behavior tests for the OpenRouter TypeSafe Jev 1.14 Decisions API mock."""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from polyweb_provider_mock.app import MockApplication
from polyweb_provider_mock.corpus import ReplayCorpusRecord
from polyweb_provider_mock.openrouter_jev import (
    _evaluate,
    _parse_request,
    _ParsedRequest,
    build_openrouter_jev_app,
)
from polyweb_provider_mock.providers import discover
from polyweb_provider_mock.store import MockStore

DECISIONS_PATH = "/openrouter/api/alpha/decisions"
AUTH_HEADERS = {"Authorization": "Bearer or-dev-mock-token"}
GEN_ID_RE = re.compile(r"^gen-dec-\d+-[A-Za-z0-9]{20}$")

STANDARD_QUESTIONS: dict[str, Any] = {
    "volatility": {
        "type": "choice",
        "instructions": "Classify temporal volatility.",
        "criteria": {
            "realtime": "Live changing facts.",
            "dynamic": "Changes daily or weekly.",
            "semi_static": "Technical docs and guides.",
            "evergreen": "Timeless facts.",
        },
    },
    "cacheable": {
        "type": "noul",
        "instructions": "Should results be cached?",
        "criteria": {"true": "Safe to cache.", "false": "PII or ephemeral."},
    },
    "sub_category": {
        "type": "choice",
        "instructions": "Classify domain category.",
        "criteria": {
            "finance_markets": "Stocks, crypto, exchange rates.",
            "weather_events": "Weather, flights, sports, breaking news.",
            "tech_news_pricing": "Recent releases, pricing, CVEs, polls.",
            "documentation": "Docs, API references, tutorials.",
            "encyclopedic": "History, science, math, geography.",
            "sensitive_or_pii": "PII, tokens, passwords, SSNs.",
        },
    },
}


@pytest.fixture(autouse=True)
def _isolate_mock_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests deterministic even when a local checkout contains .local-data/."""

    monkeypatch.setenv("POLYWEB_MOCK_DATA_DIR", str(tmp_path / "absent-local-data"))
    monkeypatch.delenv("POLYWEB_MOCK_OPENROUTER_API_KEY", raising=False)


def _payload(
    state: Any,
    *,
    model: str = "typesafe/jev-1.14",
    questions: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "model": model,
        "state": state,
        "questions": STANDARD_QUESTIONS if questions is None else questions,
    }


def _assert_wire_invariants(
    response: httpx.Response,
    questions: dict[str, Any],
    *,
    check_computed_cost: bool = True,
) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    assert sorted(body.keys()) == ["answers", "id", "model", "provider", "usage"]
    assert body["model"] == "typesafe/jev-1.14-20261014"
    assert body["provider"] == "TypeSafe"
    assert response.headers["X-Provider-Name"] == "TypeSafe"
    assert response.headers["X-Generation-Id"] == body["id"]
    assert GEN_ID_RE.fullmatch(body["id"])

    usage = body["usage"]
    assert isinstance(usage["input_tokens"], int) and usage["input_tokens"] > 0
    assert isinstance(usage["output_tokens"], int) and usage["output_tokens"] > 0
    assert usage["is_byok"] is False
    details = usage["cost_details"]
    assert details["upstream_inference_completions_cost"] == 0
    assert details["upstream_inference_cost"] == usage["cost"]
    assert details["upstream_inference_prompt_cost"] == usage["cost"]
    if check_computed_cost:
        assert usage["cost"] == round(usage["input_tokens"] * 4.2e-8, 9)

    answers = body["answers"]
    assert set(answers.keys()) == set(questions.keys())
    for name, spec in questions.items():
        ans = answers[name]
        if spec["type"] == "choice":
            assert set(ans.keys()) == {"type", "choice", "probabilities", "confidence"}
            assert ans["type"] == "choice"
            probs = ans["probabilities"]
            raw_criteria = spec["criteria"]
            expected_keys = set(
                raw_criteria.keys() if isinstance(raw_criteria, dict) else raw_criteria
            )
            assert set(probs.keys()) == expected_keys
            assert ans["choice"] in probs
            for val in probs.values():
                assert 0.0 <= val <= 1.0
                assert round(val, 2) == val
            assert round(sum(probs.values()), 6) == 1.0
            top_p = max(probs.values())
            assert probs[ans["choice"]] == top_p
            k = len(probs)
            expected_conf = 1.0 if k == 1 else round((top_p - 1.0 / k) / (1.0 - 1.0 / k), 2)
            assert ans["confidence"] == expected_conf
        else:
            assert set(ans.keys()) == {"type", "noul"}
            assert "confidence" not in ans
            assert ans["type"] == "noul"
            assert 0.0 <= ans["noul"] <= 1.0
            assert round(ans["noul"], 2) == ans["noul"]
    return body


async def test_auth_missing_malformed_and_configured_key(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = _payload({"query": "capital of France", "operation": "search"})

    for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer   "}):
        resp = await client.post(DECISIONS_PATH, json=req, headers=headers)
        assert resp.status_code == 401
        assert resp.json() == {"error": {"message": "Missing Authentication header", "code": 401}}

    ok = await client.post(DECISIONS_PATH, json=req, headers=AUTH_HEADERS)
    _assert_wire_invariants(ok, STANDARD_QUESTIONS)

    monkeypatch.setenv("POLYWEB_MOCK_OPENROUTER_API_KEY", "or-configured-secret")
    wrong = await client.post(DECISIONS_PATH, json=req, headers=AUTH_HEADERS)
    assert wrong.status_code == 401
    assert wrong.json()["error"]["code"] == 401

    good = await client.post(
        DECISIONS_PATH, json=req, headers={"Authorization": "Bearer or-configured-secret"}
    )
    _assert_wire_invariants(good, STANDARD_QUESTIONS)


async def test_request_validation_and_zod_empty_questions(client: httpx.AsyncClient) -> None:
    empty_q = await client.post(
        DECISIONS_PATH,
        json={"model": "typesafe/jev-1.14", "state": {"query": "test"}, "questions": {}},
        headers=AUTH_HEADERS,
    )
    assert empty_q.status_code == 400
    assert empty_q.headers["x-openrouter-error-origin"] == "client"
    err_body = empty_q.json()
    assert err_body["error"]["code"] == 400
    zod_issues = json.loads(err_body["error"]["message"])
    assert zod_issues == [
        {"code": "custom", "path": ["questions"], "message": "At least one question is required"}
    ]

    bad_json = await client.post(
        DECISIONS_PATH,
        content=b"{not-json",
        headers={**AUTH_HEADERS, "Content-Type": "application/json"},
    )
    assert bad_json.status_code == 400
    assert bad_json.headers["x-openrouter-error-origin"] == "client"

    for invalid_payload in (
        ["not", "an", "object"],
        {"model": "", "state": {"query": "x"}, "questions": STANDARD_QUESTIONS},
        {"model": "openai/gpt-4o", "state": {"query": "x"}, "questions": STANDARD_QUESTIONS},
        {"model": "typesafe/jev-1.14", "state": None, "questions": STANDARD_QUESTIONS},
        {"model": "typesafe/jev-1.14", "state": "   ", "questions": STANDARD_QUESTIONS},
        {"model": "typesafe/jev-1.14", "state": 42, "questions": STANDARD_QUESTIONS},
        {"model": "typesafe/jev-1.14", "state": {"query": "x"}, "questions": {"q": "not-a-dict"}},
        {
            "model": "typesafe/jev-1.14",
            "state": {"query": "x"},
            "questions": {"q": {"type": "unsupported"}},
        },
        {
            "model": "typesafe/jev-1.14",
            "state": {"query": "x"},
            "questions": {"q": {"type": "choice", "criteria": {}}},
        },
        {
            "model": "typesafe/jev-1.14",
            "state": {"query": "x"},
            "questions": {"q": {"type": "choice", "criteria": 123}},
        },
    ):
        resp = await client.post(DECISIONS_PATH, json=invalid_payload, headers=AUTH_HEADERS)
        assert resp.status_code == 400
        assert resp.headers["x-openrouter-error-origin"] == "client"
        assert resp.json()["error"]["code"] == 400


@pytest.mark.parametrize(
    "alias",
    [
        "typesafe/jev-1.14",
        "typesafe/jev-1.14.0",
        "~typesafe/jev-latest",
        "typesafe/jev-1.14-20261014",
    ],
)
async def test_supported_model_aliases_resolve_to_pinned_snapshot(
    client: httpx.AsyncClient, alias: str
) -> None:
    resp = await client.post(
        DECISIONS_PATH,
        json=_payload("AAPL stock price right now", model=alias),
        headers=AUTH_HEADERS,
    )
    body = _assert_wire_invariants(resp, STANDARD_QUESTIONS)
    assert body["model"] == "typesafe/jev-1.14-20261014"
    assert body["answers"]["volatility"]["choice"] == "realtime"
    assert body["answers"]["sub_category"]["choice"] == "finance_markets"


@pytest.mark.parametrize(
    ("state", "expected_vol", "min_prob", "expected_sub", "expected_noul"),
    [
        (
            {"query": "AAPL stock price right now", "operation": "search"},
            "realtime",
            0.96,
            "finance_markets",
            0.45,
        ),
        (
            {"query": "EUR to USD exchange rate live", "operation": "search"},
            "realtime",
            0.96,
            "finance_markets",
            0.45,
        ),
        (
            {"query": "weather in Berlin right now", "operation": "search"},
            "realtime",
            0.96,
            "weather_events",
            0.45,
        ),
        (
            {"query": "NBA live score Lakers tonight", "operation": "search"},
            "realtime",
            0.96,
            "weather_events",
            0.45,
        ),
        (
            {"query": "breaking earthquake California today", "operation": "search"},
            "realtime",
            0.96,
            "weather_events",
            0.45,
        ),
        (
            {"query": "flight status LH400 today", "operation": "search"},
            "realtime",
            0.96,
            "weather_events",
            0.45,
        ),
        (
            {"query": "current traffic conditions I-95 New York", "operation": "search"},
            "realtime",
            0.96,
            "weather_events",
            0.45,
        ),
        (
            {"url": "https://finance.yahoo.com/quote/AAPL/", "operation": "fetch"},
            "realtime",
            0.96,
            "finance_markets",
            0.45,
        ),
        (
            {"query": "this week tech releases AI models", "operation": "search"},
            "dynamic",
            0.85,
            "tech_news_pricing",
            0.80,
        ),
        (
            {"query": "AWS Lambda pricing per million requests", "operation": "search"},
            "dynamic",
            0.85,
            "tech_news_pricing",
            0.80,
        ),
        (
            {"query": "recent critical OpenSSL CVE vulnerability", "operation": "search"},
            "dynamic",
            0.85,
            "tech_news_pricing",
            0.80,
        ),
        (
            {"query": "most popular JavaScript web frameworks 2026", "operation": "search"},
            "dynamic",
            0.85,
            "tech_news_pricing",
            0.80,
        ),
        (
            {"query": "latest US presidential approval rating polls", "operation": "search"},
            "dynamic",
            0.85,
            "tech_news_pricing",
            0.80,
        ),
        (
            {"query": "Python latest stable release version", "operation": "search"},
            "dynamic",
            0.85,
            "tech_news_pricing",
            0.80,
        ),
        (
            {"query": "Python asyncio event loop documentation", "operation": "search"},
            "semi_static",
            0.88,
            "documentation",
            0.93,
        ),
        (
            {"query": "FastAPI dependency injection tutorial", "operation": "search"},
            "semi_static",
            0.88,
            "documentation",
            0.93,
        ),
        (
            {"query": "Qdrant scalar quantization configuration", "operation": "search"},
            "semi_static",
            0.88,
            "documentation",
            0.93,
        ),
        (
            {"query": "React useEffect cleanup hook docs", "operation": "search"},
            "semi_static",
            0.88,
            "documentation",
            0.93,
        ),
        (
            {"query": "PostgreSQL MVCC vacuum internals", "operation": "search"},
            "semi_static",
            0.88,
            "documentation",
            0.93,
        ),
        (
            {"query": "Docker Compose profiles syntax guide", "operation": "search"},
            "semi_static",
            0.88,
            "documentation",
            0.93,
        ),
        (
            {"query": "SQLite WAL mode concurrency behavior", "operation": "search"},
            "semi_static",
            0.88,
            "documentation",
            0.93,
        ),
        (
            {"query": "HTTP 429 Retry-After header specification", "operation": "search"},
            "semi_static",
            0.88,
            "documentation",
            0.93,
        ),
        (
            {"query": "r compiler", "operation": "search"},
            "semi_static",
            0.88,
            "documentation",
            0.93,
        ),
        (
            {"url": "https://docs.python.org/3/library/asyncio.html", "operation": "fetch"},
            "semi_static",
            0.88,
            "documentation",
            0.93,
        ),
        (
            {"query": "capital of France", "operation": "search"},
            "evergreen",
            0.92,
            "encyclopedic",
            0.95,
        ),
        (
            {"query": "Pythagorean theorem proof", "operation": "search"},
            "evergreen",
            0.92,
            "encyclopedic",
            0.95,
        ),
        (
            {"query": "quicksort worst case time complexity", "operation": "search"},
            "evergreen",
            0.92,
            "encyclopedic",
            0.95,
        ),
    ],
)
async def test_deterministic_tiers_fetch_urls_and_math_invariants(
    client: httpx.AsyncClient,
    state: dict[str, str],
    expected_vol: str,
    min_prob: float,
    expected_sub: str,
    expected_noul: float,
) -> None:
    resp = await client.post(DECISIONS_PATH, json=_payload(state), headers=AUTH_HEADERS)
    body = _assert_wire_invariants(resp, STANDARD_QUESTIONS)

    vol = body["answers"]["volatility"]
    assert vol["choice"] == expected_vol
    assert vol["probabilities"][expected_vol] >= min_prob
    assert body["answers"]["sub_category"]["choice"] == expected_sub
    assert body["answers"]["cacheable"]["noul"] == expected_noul


@pytest.mark.parametrize(
    ("query", "expected_vol"),
    [
        ("my API key sk-proj-FAKE000000000000 and SSN 123-45-6789", "evergreen"),
        ("AAPL stock price right now with password secret", "realtime"),
        ("FastAPI tutorial using bearer tok_12345", "semi_static"),
        ("lookup patient record john.doe@example.com DOB 1985-04-12", "evergreen"),
    ],
)
async def test_pii_decoupling_preserves_temporal_volatility(
    client: httpx.AsyncClient, query: str, expected_vol: str
) -> None:
    resp = await client.post(
        DECISIONS_PATH,
        json=_payload({"query": query, "operation": "search"}),
        headers=AUTH_HEADERS,
    )
    body = _assert_wire_invariants(resp, STANDARD_QUESTIONS)
    assert body["answers"]["cacheable"]["noul"] <= 0.10
    assert body["answers"]["cacheable"]["noul"] == 0.04
    assert body["answers"]["sub_category"]["choice"] == "sensitive_or_pii"
    assert body["answers"]["volatility"]["choice"] == expected_vol


async def test_arbitrary_caller_choice_criteria_and_custom_noul(client: httpx.AsyncClient) -> None:
    custom_questions: dict[str, Any] = {
        "temperature": {"type": "choice", "criteria": ["hot", "warm", "cold"]},
        "decision": {"type": "choice", "criteria": {"allow": "Allow.", "deny": "Deny."}},
        "singleton": {"type": "choice", "criteria": ["only"]},
        "relevance": {"type": "noul"},
    }
    req = _payload({"query": "custom domain signal"}, questions=custom_questions)

    first = _assert_wire_invariants(
        await client.post(DECISIONS_PATH, json=req, headers=AUTH_HEADERS), custom_questions
    )
    second = _assert_wire_invariants(
        await client.post(DECISIONS_PATH, json=req, headers=AUTH_HEADERS), custom_questions
    )
    assert first["answers"] == second["answers"]
    assert first["id"] != second["id"]
    assert first["answers"]["singleton"]["probabilities"] == {"only": 1.0}
    assert first["answers"]["singleton"]["confidence"] == 1.0


async def test_jsonl_replay_override_and_clean_fallback(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "local-data"
    recordings = data_dir / "systemone-jev" / "recordings.jsonl"
    recordings.parent.mkdir(parents=True)
    recorded_rows = [
        {
            "request": {
                "method": "POST",
                "url": "https://openrouter.ai/api/alpha/decisions",
                "body": {
                    "model": "typesafe/jev-1.14",
                    "state": {"query": "AAPL stock price right now", "operation": "search"},
                    "questions": STANDARD_QUESTIONS,
                },
            },
            "response": {
                "status": 200,
                "body": {
                    "id": "gen-dec-1000000000-OLDRECORDEDID0000000",
                    "model": "typesafe/jev-1.14-20261014",
                    "provider": "TypeSafe",
                    "answers": {
                        "volatility": {
                            "type": "choice",
                            "choice": "realtime",
                            "probabilities": {
                                "realtime": 1.0,
                                "dynamic": 0.0,
                                "semi_static": 0.0,
                                "evergreen": 0.0,
                            },
                            "confidence": 1.0,
                        },
                        "cacheable": {"type": "noul", "noul": 0.43},
                        "sub_category": {
                            "type": "choice",
                            "choice": "finance_markets",
                            "probabilities": {
                                "finance_markets": 1.0,
                                "weather_events": 0.0,
                                "tech_news_pricing": 0.0,
                                "documentation": 0.0,
                                "encyclopedic": 0.0,
                                "sensitive_or_pii": 0.0,
                            },
                            "confidence": 1.0,
                        },
                    },
                    "usage": {
                        "input_tokens": 730,
                        "output_tokens": 142,
                        "cost": 3.066e-05,
                        "is_byok": False,
                        "cost_details": {
                            "upstream_inference_cost": 3.066e-05,
                            "upstream_inference_prompt_cost": 3.066e-05,
                            "upstream_inference_completions_cost": 0,
                        },
                    },
                },
            },
        },
        {
            "provider": "openrouter",
            "operation": "decisions",
            "request": {
                "method": "POST",
                "url": "https://openrouter.ai/api/alpha/decisions",
                "body": {
                    "model": "typesafe/jev-1.14",
                    "state": {
                        "url": "https://docs.python.org/3/library/asyncio.html",
                        "operation": "fetch",
                    },
                },
            },
            "response": {
                "status": 200,
                "body": {
                    "id": "gen-dec-1000000000-OLDURLRECORD00000000",
                    "model": "typesafe/jev-1.14-20261014",
                    "provider": "TypeSafe",
                    "answers": {
                        "volatility": {
                            "type": "choice",
                            "choice": "semi_static",
                            "probabilities": {
                                "realtime": 0.0,
                                "dynamic": 0.01,
                                "semi_static": 0.99,
                                "evergreen": 0.0,
                            },
                            "confidence": 0.99,
                        },
                        "cacheable": {"type": "noul", "noul": 0.92},
                    },
                },
            },
        },
        {
            "request": {
                "method": "POST",
                "url": "https://openrouter.ai/api/alpha/decisions",
                "body": {
                    "model": "typesafe/jev-1.14",
                    "state": {"query": "bad recorded answer", "operation": "search"},
                },
            },
            "response": {
                "status": 200,
                "body": {
                    "answers": {
                        "cacheable": {"type": "noul", "noul": 0.5, "confidence": 0.9},
                    }
                },
            },
        },
        {
            "request": {
                "method": "POST",
                "url": "https://openrouter.ai/api/alpha/decisions",
                "body": {
                    "model": "typesafe/jev-1.14",
                    "state": {"query": "non-mapping answers", "operation": "search"},
                },
            },
            "response": {"status": 200, "body": {"answers": "not-a-dict"}},
        },
        {
            "request": {
                "method": "POST",
                "url": "https://openrouter.ai/api/alpha/decisions",
                "body": {
                    "model": "typesafe/jev-1.14",
                    "state": {"query": "error row", "operation": "search"},
                },
            },
            "response": {"status": 400, "body": {"error": {"code": 400, "message": "bad"}}},
        },
        {
            "request": {
                "method": "POST",
                "url": "https://openrouter.ai/api/alpha/decisions",
                "body": {
                    "model": "typesafe/jev-1.14",
                    "state": {"query": "partial usage row", "operation": "search"},
                },
            },
            "response": {
                "status": 200,
                "body": {
                    "answers": {"cacheable": {"type": "noul", "noul": 0.77}},
                    "usage": {"input_tokens": 100},
                },
            },
        },
    ]
    recordings.write_text("\n".join(json.dumps(r) for r in recorded_rows) + "\n", encoding="utf-8")
    monkeypatch.setenv("POLYWEB_MOCK_DATA_DIR", str(data_dir))

    # Matching query replays recorded answers with a freshly regenerated generation ID.
    replayed = _assert_wire_invariants(
        await client.post(
            DECISIONS_PATH,
            json=_payload({"query": "  aapl  stock price right now ", "operation": "search"}),
            headers=AUTH_HEADERS,
        ),
        STANDARD_QUESTIONS,
    )
    assert replayed["id"] != "gen-dec-1000000000-OLDRECORDEDID0000000"
    assert replayed["answers"]["cacheable"]["noul"] == 0.43
    assert replayed["answers"]["volatility"]["probabilities"]["realtime"] == 1.0
    assert replayed["usage"]["input_tokens"] == 730

    # Matching explicit openrouter/decisions URL row replays subset of questions cleanly.
    subset_questions = {k: STANDARD_QUESTIONS[k] for k in ("volatility", "cacheable")}
    replayed_url = _assert_wire_invariants(
        await client.post(
            DECISIONS_PATH,
            json=_payload(
                {"url": "https://DOCS.PYTHON.ORG/3/library/asyncio.html", "operation": "fetch"},
                questions=subset_questions,
            ),
            headers=AUTH_HEADERS,
        ),
        subset_questions,
    )
    assert replayed_url["id"] != "gen-dec-1000000000-OLDURLRECORD00000000"
    assert replayed_url["answers"]["cacheable"]["noul"] == 0.92
    assert replayed_url["answers"]["volatility"]["probabilities"]["semi_static"] == 0.99

    # Incompatible question criteria falls back cleanly to deterministic classifier.
    custom_q = {"volatility": {"type": "choice", "criteria": ["fast", "slow"]}}
    fallback = _assert_wire_invariants(
        await client.post(
            DECISIONS_PATH,
            json=_payload({"query": "AAPL stock price right now"}, questions=custom_q),
            headers=AUTH_HEADERS,
        ),
        custom_q,
    )
    assert set(fallback["answers"]["volatility"]["probabilities"].keys()) == {"fast", "slow"}

    # Malformed replayed noul (containing forbidden confidence key) falls back cleanly.
    bad_replay = _assert_wire_invariants(
        await client.post(
            DECISIONS_PATH,
            json=_payload(
                {"query": "bad recorded answer"},
                questions={"cacheable": STANDARD_QUESTIONS["cacheable"]},
            ),
            headers=AUTH_HEADERS,
        ),
        {"cacheable": STANDARD_QUESTIONS["cacheable"]},
    )
    assert bad_replay["answers"]["cacheable"] == {"type": "noul", "noul": 0.95}

    # Non-mapping answers, non-200 rows, missing question types, empty state, and partial usage.
    for query in ("non-mapping answers", "error row"):
        resp = _assert_wire_invariants(
            await client.post(
                DECISIONS_PATH,
                json=_payload({"query": query}),
                headers=AUTH_HEADERS,
            ),
            STANDARD_QUESTIONS,
        )
        assert resp["answers"]["volatility"]["choice"] == "evergreen"

    partial_usage = _assert_wire_invariants(
        await client.post(
            DECISIONS_PATH,
            json=_payload(
                {"query": "partial usage row"},
                questions={"cacheable": STANDARD_QUESTIONS["cacheable"]},
            ),
            headers=AUTH_HEADERS,
        ),
        {"cacheable": STANDARD_QUESTIONS["cacheable"]},
    )
    assert partial_usage["answers"]["cacheable"] == {"type": "noul", "noul": 0.77}

    empty_state = _assert_wire_invariants(
        await client.post(DECISIONS_PATH, json=_payload({}), headers=AUTH_HEADERS),
        STANDARD_QUESTIONS,
    )
    assert empty_state["answers"]["volatility"]["choice"] == "evergreen"

    wrong_type_q = {"cacheable": {"type": "choice", "criteria": ["yes", "no"]}}
    wrong_type = _assert_wire_invariants(
        await client.post(
            DECISIONS_PATH,
            json=_payload({"query": "partial usage row"}, questions=wrong_type_q),
            headers=AUTH_HEADERS,
        ),
        wrong_type_q,
    )
    assert set(wrong_type["answers"]["cacheable"]["probabilities"].keys()) == {"yes", "no"}


async def test_openrouter_host_dispatch_and_admin_isolation(store: MockStore) -> None:
    plugins = discover()
    assert "openrouter" not in plugins
    assert len(plugins) == 10

    app = MockApplication(store, plugins, admin_token="s3cret", rng=random.Random(1))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as http:
        health = await http.get("/_mock/health")
        assert health.json()["providers"] == sorted(plugins)
        assert (await http.get("/_mock/keys")).status_code == 401

        # Local mock host path works without admin_token (uses OpenRouter Bearer auth).
        local_resp = await http.post(
            DECISIONS_PATH,
            json=_payload({"query": "capital of France"}),
            headers=AUTH_HEADERS,
        )
        _assert_wire_invariants(local_resp, STANDARD_QUESTIONS)

        # Impersonated OpenRouter Host header routes POST /api/alpha/decisions cleanly too.
        host_resp = await http.post(
            "/api/alpha/decisions",
            json=_payload({"query": "weather in Berlin right now"}),
            headers={**AUTH_HEADERS, "Host": "openrouter.ai"},
        )
        host_body = _assert_wire_invariants(host_resp, STANDARD_QUESTIONS)
        assert host_body["answers"]["volatility"]["choice"] == "realtime"
        assert host_body["answers"]["sub_category"]["choice"] == "weather_events"


async def test_auth_non_ascii_bearer_and_whitespace_api_key(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = _payload({"query": "capital of France", "operation": "search"})
    monkeypatch.setenv("POLYWEB_MOCK_OPENROUTER_API_KEY", "or-configured-secret")

    non_ascii = await client.post(
        DECISIONS_PATH,
        json=req,
        headers=[(b"authorization", b"Bearer caf\xe9")],
    )
    assert non_ascii.status_code == 401
    assert non_ascii.json() == {"error": {"message": "Invalid Authentication header", "code": 401}}

    # Whitespace-only direct api_key behaves like unset; padded api_key is stripped uniformly.
    monkeypatch.delenv("POLYWEB_MOCK_OPENROUTER_API_KEY", raising=False)
    blank_app = build_openrouter_jev_app(api_key="   ")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=blank_app), base_url="http://localhost"
    ) as http:
        _assert_wire_invariants(
            await http.post(DECISIONS_PATH, json=req, headers=AUTH_HEADERS), STANDARD_QUESTIONS
        )

    padded_app = build_openrouter_jev_app(api_key="  or-direct-secret  ")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=padded_app), base_url="http://localhost"
    ) as http:
        bad = await http.post(
            DECISIONS_PATH, json=req, headers=[(b"authorization", b"Bearer caf\xe9")]
        )
        assert bad.status_code == 401
        good = await http.post(
            DECISIONS_PATH, json=req, headers={"Authorization": "Bearer or-direct-secret"}
        )
        _assert_wire_invariants(good, STANDARD_QUESTIONS)


@pytest.mark.parametrize("raw_body", [b"\xff\xfe\xfd", b"\x80"])
async def test_invalid_utf8_request_body_returns_400(
    client: httpx.AsyncClient, raw_body: bytes
) -> None:
    resp = await client.post(
        DECISIONS_PATH,
        content=raw_body,
        headers={**AUTH_HEADERS, "Content-Type": "application/json"},
    )
    assert resp.status_code == 400
    assert resp.headers["x-openrouter-error-origin"] == "client"
    assert resp.json() == {"error": {"message": "Invalid JSON request body", "code": 400}}


async def test_deterministic_cost_preserves_nine_decimal_places(
    client: httpx.AsyncClient,
) -> None:
    # Choose a payload whose input_tokens % 5 != 0 so the 9th decimal digit is non-zero.
    found_ninth_digit = False
    for pad in range(5):
        resp = await client.post(
            DECISIONS_PATH,
            json=_payload({"query": f"capital of France {'x' * pad}", "operation": "search"}),
            headers=AUTH_HEADERS,
        )
        body = _assert_wire_invariants(resp, STANDARD_QUESTIONS)
        tokens = body["usage"]["input_tokens"]
        if tokens % 5 != 0:
            found_ninth_digit = True
            assert body["usage"]["cost"] == round(tokens * 4.2e-8, 9)
            assert body["usage"]["cost"] != round(tokens * 4.2e-8, 8)
            break
    assert found_ninth_digit


def _corrupt_jsonl_row(query: str, body: dict[str, Any]) -> str:
    return json.dumps(
        {
            "request": {
                "method": "POST",
                "url": "https://openrouter.ai/api/alpha/decisions",
                "body": {"model": "typesafe/jev-1.14", "state": {"query": query}},
            },
            "response": {"status": 200, "body": body},
        },
        allow_nan=True,
    )


async def test_corrupt_jsonl_recordings_fail_open_without_500(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "corrupt-local-data"
    recordings = data_dir / "systemone-jev" / "recordings.jsonl"
    recordings.parent.mkdir(parents=True)

    valid_choice = {
        "type": "choice",
        "choice": "evergreen",
        "probabilities": {"realtime": 0.0, "dynamic": 0.0, "semi_static": 0.0, "evergreen": 1.0},
        "confidence": 1.0,
    }
    valid_usage: dict[str, Any] = {
        "input_tokens": 700,
        "output_tokens": 96,
        "cost": 2.94e-05,
        "is_byok": False,
        "cost_details": {
            "upstream_inference_cost": 2.94e-05,
            "upstream_inference_prompt_cost": 2.94e-05,
            "upstream_inference_completions_cost": 0,
        },
    }

    bad_answer_cases: list[tuple[str, dict[str, Any]]] = [
        (
            "nan prob row",
            {
                "volatility": {
                    **valid_choice,
                    "probabilities": {
                        "realtime": float("nan"),
                        "dynamic": 0.0,
                        "semi_static": 0.0,
                        "evergreen": 1.0,
                    },
                }
            },
        ),
        (
            "inf prob row",
            {
                "volatility": {
                    **valid_choice,
                    "probabilities": {
                        "realtime": float("inf"),
                        "dynamic": 0.0,
                        "semi_static": 0.0,
                        "evergreen": 0.0,
                    },
                }
            },
        ),
        ("nan conf row", {"volatility": {**valid_choice, "confidence": float("nan")}}),
        ("huge conf row", {"volatility": {**valid_choice, "confidence": 99.0}}),
        (
            "str prob row",
            {
                "volatility": {
                    **valid_choice,
                    "probabilities": {
                        "realtime": "corrupt",
                        "dynamic": 0.0,
                        "semi_static": 0.0,
                        "evergreen": 1.0,
                    },
                }
            },
        ),
        (
            "bool prob row",
            {
                "volatility": {
                    **valid_choice,
                    "probabilities": {
                        "realtime": True,
                        "dynamic": False,
                        "semi_static": False,
                        "evergreen": False,
                    },
                }
            },
        ),
        (
            "out of range prob row",
            {
                "volatility": {
                    **valid_choice,
                    "probabilities": {
                        "realtime": -0.1,
                        "dynamic": 0.0,
                        "semi_static": 0.0,
                        "evergreen": 1.1,
                    },
                }
            },
        ),
        ("nan noul row", {"cacheable": {"type": "noul", "noul": float("nan")}}),
        ("inf noul row", {"cacheable": {"type": "noul", "noul": float("inf")}}),
        ("bool noul row", {"cacheable": {"type": "noul", "noul": True}}),
    ]

    bad_usage_cases: list[tuple[str, dict[str, Any]]] = [
        (
            "bad input tokens type",
            {"input_tokens": "bad", "cost_details": {"upstream_inference_completions_cost": 0}},
        ),
        ("bool input tokens", {**valid_usage, "input_tokens": True}),
        ("neg input tokens", {**valid_usage, "input_tokens": -1}),
        ("float output tokens", {**valid_usage, "output_tokens": 1.5}),
        ("nan cost", {**valid_usage, "cost": float("nan")}),
        ("inf cost", {**valid_usage, "cost": float("inf")}),
        ("neg cost", {**valid_usage, "cost": -0.01}),
        ("str is_byok", {**valid_usage, "is_byok": "false"}),
        (
            "inf detail cost",
            {
                **valid_usage,
                "cost_details": {
                    **valid_usage["cost_details"],
                    "upstream_inference_cost": float("inf"),
                },
            },
        ),
        (
            "nan detail prompt cost",
            {
                **valid_usage,
                "cost_details": {
                    **valid_usage["cost_details"],
                    "upstream_inference_prompt_cost": float("nan"),
                },
            },
        ),
        (
            "neg detail comp cost",
            {
                **valid_usage,
                "cost_details": {
                    **valid_usage["cost_details"],
                    "upstream_inference_completions_cost": -1,
                },
            },
        ),
    ]

    lines = [_corrupt_jsonl_row(q, {"answers": ans}) for q, ans in bad_answer_cases]
    lines.extend(
        _corrupt_jsonl_row(
            q,
            {"answers": {"cacheable": {"type": "noul", "noul": 0.73}}, "usage": bad_usage},
        )
        for q, bad_usage in bad_usage_cases
    )
    lines.append(
        _corrupt_jsonl_row(
            "stray keys row",
            {
                "answers": {
                    "volatility": {**valid_choice, "leaked": float("nan")},
                    "cacheable": {"type": "noul", "noul": 0.66, "extra": float("inf")},
                },
                "usage": {**valid_usage, "extra_usage": float("nan")},
            },
        )
    )
    recordings.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("POLYWEB_MOCK_DATA_DIR", str(data_dir))

    for query, ans in bad_answer_cases:
        q_name = next(iter(ans))
        subset = {q_name: STANDARD_QUESTIONS[q_name]}
        resp = await client.post(
            DECISIONS_PATH, json=_payload({"query": query}, questions=subset), headers=AUTH_HEADERS
        )
        body = _assert_wire_invariants(resp, subset)
        if q_name == "cacheable":
            assert body["answers"]["cacheable"] == {"type": "noul", "noul": 0.95}
        else:
            assert body["answers"]["volatility"]["probabilities"]["evergreen"] == 0.96

    cacheable_only = {"cacheable": STANDARD_QUESTIONS["cacheable"]}
    for query, _ in bad_usage_cases:
        resp = await client.post(
            DECISIONS_PATH,
            json=_payload({"query": query}, questions=cacheable_only),
            headers=AUTH_HEADERS,
        )
        body = _assert_wire_invariants(resp, cacheable_only, check_computed_cost=True)
        assert body["answers"]["cacheable"] == {"type": "noul", "noul": 0.73}

    stray_q = {k: STANDARD_QUESTIONS[k] for k in ("volatility", "cacheable")}
    stray_resp = await client.post(
        DECISIONS_PATH,
        json=_payload({"query": "stray keys row"}, questions=stray_q),
        headers=AUTH_HEADERS,
    )
    stray_body = _assert_wire_invariants(stray_resp, stray_q)
    assert stray_body["answers"]["cacheable"] == {"type": "noul", "noul": 0.66}
    assert set(stray_body["usage"].keys()) == {
        "input_tokens",
        "output_tokens",
        "cost",
        "is_byok",
        "cost_details",
    }


async def test_replay_mutation_does_not_corrupt_cached_corpus() -> None:
    record = ReplayCorpusRecord(
        provider="systemone-jev",
        operation="classify",
        key="capital of france",
        status_code=200,
        payload={
            "answers": {
                "volatility": {
                    "type": "choice",
                    "choice": "evergreen",
                    "probabilities": {
                        "realtime": 0.0,
                        "dynamic": 0.0,
                        "semi_static": 0.0,
                        "evergreen": 1.0,
                    },
                    "confidence": 1.0,
                },
                "cacheable": {"type": "noul", "noul": 0.91},
            },
            "usage": {
                "input_tokens": 710,
                "output_tokens": 96,
                "cost": 2.982e-05,
                "is_byok": False,
                "cost_details": {
                    "upstream_inference_cost": 2.982e-05,
                    "upstream_inference_prompt_cost": 2.982e-05,
                    "upstream_inference_completions_cost": 0,
                },
            },
        },
    )

    class _InMemoryLoader:
        def load_records(self, provider: str, operation: str) -> tuple[ReplayCorpusRecord, ...]:
            if (provider, operation) == ("systemone-jev", "classify"):
                return (record,)
            return ()

        def find_match(self, provider: str, operation: str, key: str) -> ReplayCorpusRecord | None:
            if (provider, operation) == ("systemone-jev", "classify") and (
                key == "capital of France"
            ):
                return record
            return None

    loader = _InMemoryLoader()
    subset = {k: STANDARD_QUESTIONS[k] for k in ("volatility", "cacheable")}
    req_payload = _payload({"query": "capital of France"}, questions=subset)
    parsed = _parse_request(req_payload)
    assert isinstance(parsed, _ParsedRequest)

    # Mutate returned replay dicts in place and confirm the cached record & next replay stay intact.
    answers, usage = _evaluate(parsed, 128, loader)
    answers["volatility"]["probabilities"]["evergreen"] = 0.0
    answers["cacheable"]["noul"] = 0.0
    usage["cost_details"]["upstream_inference_cost"] = 999.0

    assert record.payload["answers"]["volatility"]["probabilities"]["evergreen"] == 1.0
    assert record.payload["answers"]["cacheable"]["noul"] == 0.91
    assert record.payload["usage"]["cost_details"]["upstream_inference_cost"] == 2.982e-05

    app = build_openrouter_jev_app(corpus=loader)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as http:
        replayed = _assert_wire_invariants(
            await http.post(DECISIONS_PATH, json=req_payload, headers=AUTH_HEADERS), subset
        )
        assert replayed["answers"]["volatility"]["probabilities"]["evergreen"] == 1.0
        assert replayed["answers"]["cacheable"]["noul"] == 0.91
        assert replayed["usage"]["cost_details"]["upstream_inference_cost"] == 2.982e-05


async def test_openrouter_v1_embeddings_deterministic_validation_and_replay(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "/openrouter/api/v1/embeddings"
    assert (
        await client.post(path, json={"model": "baai/bge-m3", "input": "hi"})
    ).status_code == 401
    for bad in (
        ["not-obj"],
        {"model": "", "input": "hi"},
        {"model": "baai/bge-m3", "input": ""},
        {"model": "baai/bge-m3", "input": []},
        {"model": "baai/bge-m3", "input": ["ok", "  "]},
        {"model": "baai/bge-m3", "input": "hi", "dimensions": 0},
        {"model": "baai/bge-m3", "input": "hi", "dimensions": True},
    ):
        assert (await client.post(path, json=bad, headers=AUTH_HEADERS)).status_code == 400

    for model, expected_dim in (
        ("baai/bge-m3", 1024),
        ("openai/text-embedding-3-small", 1536),
        ("custom/embed-v1", 512),
    ):
        resp = await client.post(
            path, json={"model": model, "input": "hello"}, headers=AUTH_HEADERS
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["object"] == "list" and body["model"] == model
        vec = body["data"][0]["embedding"]
        assert len(vec) == expected_dim
        assert sum(x * x for x in vec) == pytest.approx(1.0, abs=1e-6)

    batch = await client.post(
        path,
        json={"model": "baai/bge-m3", "input": ["alpha", "beta"], "dimensions": 8},
        headers=AUTH_HEADERS,
    )
    batch2 = await client.post(
        "/api/v1/embeddings",
        json={"model": "baai/bge-m3", "input": ["alpha", "beta"], "dimensions": 8},
        headers={**AUTH_HEADERS, "Host": "openrouter.ai"},
    )
    assert batch.status_code == 200 and batch2.status_code == 200
    assert batch.json()["data"] == batch2.json()["data"]
    assert len(batch.json()["data"]) == 2 and len(batch.json()["data"][0]["embedding"]) == 8

    # JSONL replay via POLYWEB_MOCK_DATA_DIR
    data_dir = tmp_path / "or-emb"
    rec_file = data_dir / "openrouter-embeddings" / "rec.jsonl"
    rec_file.parent.mkdir(parents=True)
    rec_vec = [0.6, 0.8, 0.0, 0.0]
    rec_file.write_text(
        json.dumps(
            {
                "provider": "openrouter",
                "operation": "embeddings",
                "key": "baai/bge-m3|4|polyweb cache health probe",
                "status_code": 200,
                "payload": {
                    "object": "list",
                    "model": "parasail-bge-m3",
                    "provider": "Parasail",
                    "data": [{"object": "embedding", "index": 0, "embedding": rec_vec}],
                    "usage": {
                        "prompt_tokens": 8,
                        "total_tokens": 8,
                        "cost": 8e-8,
                        "is_byok": False,
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("POLYWEB_MOCK_DATA_DIR", str(data_dir))
    replayed = await client.post(
        path,
        json={"model": "baai/bge-m3", "input": ["polyweb cache health probe"], "dimensions": 4},
        headers=AUTH_HEADERS,
    )
    rb = replayed.json()
    assert replayed.status_code == 200 and rb["provider"] == "Parasail"
    assert rb["model"] == "parasail-bge-m3" and rb["data"][0]["embedding"] == rec_vec


async def test_openrouter_v1_rerank_deterministic_validation_and_replay(
    client: httpx.AsyncClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = "/openrouter/api/v1/rerank"
    req = {"model": "mongodb/rerank-3-lite", "query": "reciprocal rank fusion", "documents": ["a"]}
    assert (await client.post(path, json=req)).status_code == 401
    for bad in (
        ["not-obj"],
        {"model": " ", "query": "q", "documents": ["a"]},
        {"query": "", "documents": ["a"]},
        {"query": "q", "documents": []},
        {"query": "q", "documents": [{"text": ""}]},
        {"query": "q", "documents": ["a"], "top_n": 0},
        {"query": "q", "documents": ["a"], "topN": True},
    ):
        assert (await client.post(path, json=bad, headers=AUTH_HEADERS)).status_code == 400

    docs: list[Any] = [
        {"text": "weather forecast paris"},
        "what is reciprocal rank fusion explanation",
        "reciprocal rank fusion",
    ]
    r = await client.post(
        "/api/v1/rerank",
        json={
            "model": "mongodb/rerank-3-lite",
            "query": "reciprocal rank fusion",
            "documents": docs,
            "topN": 2,
        },
        headers={**AUTH_HEADERS, "Host": "openrouter.ai"},
    )
    assert r.status_code == 200
    body = r.json()
    assert len(body["results"]) == 2
    assert body["results"][0]["index"] == 2
    assert body["results"][0]["document"] == {"text": "reciprocal rank fusion"}
    assert (
        0.0 <= body["results"][1]["relevance_score"] <= body["results"][0]["relevance_score"] <= 1.0
    )

    # JSONL replay via POLYWEB_MOCK_DATA_DIR
    data_dir = tmp_path / "or-rr"
    rec_file = data_dir / "openrouter-rerank" / "rec.jsonl"
    rec_file.parent.mkdir(parents=True)
    rec_file.write_text(
        json.dumps(
            {
                "provider": "openrouter",
                "operation": "rerank",
                "key": "mongodb/rerank-3-lite|what is rrf|rrf guide||paris weather",
                "request": {
                    "method": "POST",
                    "url": "https://openrouter.ai/api/v1/rerank",
                    "body": {
                        "model": "mongodb/rerank-3-lite",
                        "query": "what is rrf",
                        "documents": ["rrf guide", "paris weather"],
                    },
                },
                "response": {
                    "status": 200,
                    "body": {
                        "model": "rerank-3-lite",
                        "provider": "VoyageAI by MongoDB",
                        "results": [
                            {"index": 0, "relevance_score": 0.772},
                            {"index": 1, "relevance_score": 0.298},
                        ],
                        "usage": {"total_tokens": 13, "cost": 2.6e-7},
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("POLYWEB_MOCK_DATA_DIR", str(data_dir))
    rep = await client.post(
        path,
        json={
            "model": "mongodb/rerank-3-lite",
            "query": "what is rrf",
            "documents": ["rrf guide", "paris weather"],
            "top_n": 2,
        },
        headers=AUTH_HEADERS,
    )
    rb = rep.json()
    assert rep.status_code == 200 and rb["provider"] == "VoyageAI by MongoDB"
    assert [(x["index"], x["relevance_score"]) for x in rb["results"]] == [(0, 0.772), (1, 0.298)]


async def test_openrouter_discovery_catalog_and_chat_probe_routes(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Public catalog GET routes work without auth and return deterministic normalized catalogs.
    emb = await client.get("/openrouter/api/v1/embeddings/models")
    assert emb.status_code == 200
    emb_ids = [m["id"] for m in emb.json()["data"]]
    assert "openai/text-embedding-3-small" in emb_ids and "baai/bge-m3" in emb_ids

    rr = await client.get("/openrouter/api/v1/rerank/models")
    assert rr.status_code == 200
    rr_ids = [m["id"] for m in rr.json()["data"]]
    assert "mongodb/rerank-3-lite" in rr_ids and "cohere/rerank-v3.5" in rr_ids

    all_models = await client.get("/openrouter/api/v1/models")
    assert all_models.status_code == 200
    all_ids = [m["id"] for m in all_models.json()["data"]]
    assert "typesafe/jev-1.14" in all_ids and "openai/gpt-4o-mini" in all_ids

    decisions_only = await client.get(
        "/openrouter/api/v1/models", params={"output_modalities": "decisions"}
    )
    assert decisions_only.status_code == 200
    assert [m["id"] for m in decisions_only.json()["data"]] == ["typesafe/jev-1.14"]

    # Configured key rejects invalid Authorization header even on catalog GET routes.
    monkeypatch.setenv("POLYWEB_MOCK_OPENROUTER_API_KEY", "or-secret-cat")
    bad_auth = await client.get("/openrouter/api/v1/models", headers=AUTH_HEADERS)
    assert bad_auth.status_code == 401
    good_auth = await client.get(
        "/openrouter/api/v1/models", headers={"Authorization": "Bearer or-secret-cat"}
    )
    assert good_auth.status_code == 200

    # Lightweight chat completions route supports LLM live probes.
    chat = await client.post(
        "/openrouter/api/v1/chat/completions",
        json={"model": "openai/gpt-4o-mini", "messages": [{"role": "user", "content": "ok"}]},
        headers={"Authorization": "Bearer or-secret-cat"},
    )
    assert chat.status_code == 200
    assert chat.json()["choices"][0]["message"]["content"] == "ok"


async def test_openrouter_host_dispatch_for_discovery_routes(store: MockStore) -> None:
    app = MockApplication(store, discover(), admin_token="s3cret", rng=random.Random(2))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as http:
        resp = await http.get(
            "/api/v1/models",
            params={"output_modalities": "decisions"},
            headers={"Host": "openrouter.ai"},
        )
        assert resp.status_code == 200
        assert [m["id"] for m in resp.json()["data"]] == ["typesafe/jev-1.14"]
