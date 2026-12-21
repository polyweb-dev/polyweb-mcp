"""Offline unit tests for the OpenRouter TypeSafe Jev 1.14 classifier adapter."""

from __future__ import annotations

import json
import math

import httpx
import pytest

from polyweb.adapters.cache_classifier import (
    DEFAULT_GEMINI_BASE_URL,
    DEFAULT_GEMINI_DECISIONS_MODEL,
    DEFAULT_JEV_MODEL,
    MAX_QUERY_CHARS,
    GeminiDecisionsAdapter,
    JevClassificationResult,
    OpenRouterJevClassifierAdapter,
    QueryClassifierAdapter,
    RemoteClassificationResult,
    _resolve_gemini_endpoint,
    build_query_classifier,
)
from polyweb.models.cache import (
    CacheVolatilityTier,
    ClassificationResult,
    ClassifierBackendKind,
    EffectiveCachePolicy,
)

_SECRET = "sk-or-v1-test-secret-do-not-leak"
_RESOLVED = "typesafe/jev-1.14-20261014"
_T, _B, _Adapter = CacheVolatilityTier, ClassifierBackendKind, OpenRouterJevClassifierAdapter
_POLICIES = {
    "hi": EffectiveCachePolicy(cache_ttl_seconds=3600, fetch_cache_ttl_seconds=86400),
    "dyn": EffectiveCachePolicy(cache_ttl_dynamic_seconds=120),
    "semi": EffectiveCachePolicy(cache_ttl_seconds=450),
    "ever": EffectiveCachePolicy(cache_ttl_evergreen_seconds=86400),
    "fetch": EffectiveCachePolicy(fetch_cache_ttl_seconds=3600),
    "off": EffectiveCachePolicy(cache_enabled=False),
    "zero": EffectiveCachePolicy(cache_ttl_seconds=0),
}


def _jev(
    *,
    vol="evergreen",
    conf=0.96,
    probs=None,
    noul=0.95,
    sub="encyclopedic",
    model=_RESOLVED,
    c_type="noul",
):
    vol_ans = {"type": "choice", "choice": vol}
    for key, val in (("confidence", conf), ("probabilities", probs)):
        if val is not None:
            vol_ans[key] = val
    ans = {
        "volatility": vol_ans,
        "cacheable": {"type": c_type, "noul": noul},
        "sub_category": {"type": "choice", "choice": sub},
    }
    return {"answers": ans, **({} if model is None else {"model": model})}


def _raw(**kwargs):
    return json.dumps(_jev(**kwargs)).encode()


def _raw_conf(tok: bytes) -> bytes:
    return _raw(conf=0).replace(b'"confidence": 0', b'"confidence": ' + tok)


def _client(handler, *, follow_redirects: bool = False, timeout=30.0, auth=None):
    transport = httpx.MockTransport(handler)
    return httpx.AsyncClient(
        transport=transport, follow_redirects=follow_redirects, timeout=timeout, auth=auth
    )


@pytest.mark.parametrize(
    ("label", "sub", "tier", "ttl", "pol_key", "op", "model"),
    [
        ("Realtime", "weather_events", _T.REALTIME, 0, "hi", "search", _RESOLVED),
        ("realtime", "finance_markets", _T.REALTIME, 0, "hi", "fetch", "typesafe/jev\r\nX: 1"),
        ("Dynamic", "tech_news_pricing", _T.DYNAMIC, 120, "dyn", "search", _RESOLVED),
        ("Semi-Static", "documentation", _T.SEMI_STATIC, 450, "semi", "search", _RESOLVED),
        ("Evergreen", "encyclopedic", _T.EVERGREEN, 86400, "ever", "search", _RESOLVED),
        ("semi_static", "documentation", _T.SEMI_STATIC, 3600, "fetch", "fetch", None),
        ("evergreen", "encyclopedic", _T.EVERGREEN, 0, "off", "search", ""),
        ("evergreen", "encyclopedic", _T.EVERGREEN, 0, "zero", "search", "m" * 257),
    ],
)
async def test_classify_wire_contract_tiers_and_policy_clamping(
    label, sub, tier, ttl, pol_key, op, model
):
    captured: list[httpx.Request] = []
    noul = 0.6 if tier is _T.REALTIME else 0.92

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append(req)
        return httpx.Response(200, json=_jev(vol=label, sub=sub, noul=noul, model=model))

    t = None if op == "fetch" else httpx.Timeout(30.0)
    async with _client(handler, follow_redirects=True, timeout=t, auth=("other", "pass")) as http:
        adapter = _Adapter(api_key=_SECRET, timeout_seconds=1.25, client=http)
        assert isinstance(adapter, QueryClassifierAdapter)
        res = await adapter.classify("  sample query  ", policy=_POLICIES[pol_key], operation=op)

    assert isinstance(res, ClassificationResult) and isinstance(res, JevClassificationResult)
    assert (res.category, res.sub_category, res.recommended_ttl_seconds) == (tier, sub, ttl)
    assert res.cacheable is (ttl > 0) and res.source is _B.SYSTEMONE_HTTP
    assert res.cacheable_score == noul and res.inference_ms >= 0.0
    assert res.model == (_RESOLVED if model == _RESOLVED else DEFAULT_JEV_MODEL)
    req = captured[0]
    assert req.method == "POST" and str(req.url) == "https://openrouter.ai/api/alpha/decisions"
    assert req.headers["authorization"] == f"Bearer {_SECRET}"
    assert req.headers["accept"] == "application/json"
    assert req.extensions["timeout"] == dict.fromkeys(("connect", "read", "write", "pool"), 1.25)
    body = json.loads(req.content)
    assert body["model"] == DEFAULT_JEV_MODEL
    assert set(body["questions"]) == {"volatility", "cacheable", "sub_category"}
    assert body["state"] == {("url" if op == "fetch" else "query"): "sample query", "operation": op}


@pytest.mark.parametrize(
    ("vol", "sub", "noul", "ttl", "ok", "token"),
    [
        ("evergreen", "sensitive_or_pii", 0.03, 0, False, "sensitive_or_pii"),
        ("evergreen", "sensitive_or_pii", 0.95, 0, False, "sensitive_or_pii"),
        ("semi_static", "documentation", -0.0, 0, False, "0.00"),
        ("semi_static", "documentation", 0.49, 0, False, "below threshold"),
        ("semi_static", "documentation", 0.50, 300, True, "semi_static/documentation"),
    ],
)
async def test_pii_and_cacheable_threshold_decoupling(vol, sub, noul, ttl, ok, token):
    async with _client(lambda _: httpx.Response(200, json=_jev(vol=vol, sub=sub, noul=noul))) as h:
        res = await _Adapter(api_key=_SECRET, client=h).classify("query")
    assert res.category is _T(vol) and res.sub_category == sub and "-0.00" not in res.reason
    assert res.cacheable_score is not None and math.copysign(1.0, res.cacheable_score) == 1.0
    assert (res.recommended_ttl_seconds, res.cacheable) == (ttl, ok) and token in res.reason


@pytest.mark.parametrize(
    ("conf", "probs", "expected"),
    [
        (0.96, None, 0.96),
        (-0.0, None, 0.0),
        (0.0, {"realtime": 0.25, "dynamic": 0.25, "semi_static": 0.25, "evergreen": 0.25}, 0.0),
        (None, {"realtime": 0.0, "dynamic": 0.02, "semi_static": 0.97, "evergreen": 0.01}, 0.96),
        (None, {"evergreen": 1.0}, 1.0),
        (None, {"evergreen": 0.0}, 0.0),
    ],
)
async def test_confidence_derivation_and_bounds(conf, probs, expected):
    async with _client(lambda _: httpx.Response(200, json=_jev(conf=conf, probs=probs))) as http:
        res = await _Adapter(api_key=_SECRET, client=http).classify("math")
    assert res.confidence == expected and math.copysign(1.0, res.confidence) == 1.0


@pytest.mark.parametrize(
    ("status", "raw", "exc_type"),
    [(302, b"", ValueError), (204, b"", ValueError), (401, b'{"error":{}}', httpx.HTTPStatusError)],
)
async def test_strict_malformed_response_and_redirect_rejection(status, raw, exc_type):
    hdrs = {"Location": "https://evil.example/steal"} if status == 302 else {}
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, content=raw, headers=hdrs)

    async with _client(handler, follow_redirects=True) as http:
        with pytest.raises(exc_type) as exc_info:
            await _Adapter(api_key=_SECRET, client=http).classify("France")
    assert calls == 1 and "evil.example" not in str(exc_info.value)
    if status != 302:
        return
    dup_probs = ({"Evergreen": 0.1, "evergreen": 0.9}, {"z" * 120: 2.0})
    bad_bodies = (
        b"<html>",
        b"[]",
        b"{}",
        b'{"answers":{"volatility":{"type":"noul"}}}',
        *(_raw(**kw) for kw in ({"vol": 123}, {"vol": "x" * 120}, {"conf": True}, {"conf": 1.01})),
        *(_raw(conf=None, probs=p) for p in (None, [], {"": 1.0}, {"evergreen": True}, *dup_probs)),
        *(_raw(**kw) for kw in ({"c_type": "choice"}, {"noul": -0.1}, {"sub": "y" * 120})),
        *(_raw_conf(tok) for tok in (b"NaN", b"Infinity", b"1" + b"0" * 400)),
    )
    for body in bad_bodies:
        async with _client(lambda _, b=body: httpx.Response(200, content=b)) as http:
            with pytest.raises(ValueError) as bad_exc:
                await _Adapter(api_key=_SECRET, client=http).classify("France")
            assert len(str(bad_exc.value)) < 120


async def test_boundary_validation_endpoint_normalization_and_secret_hygiene():
    ap = "allow_private_endpoints"
    bad_types = [(f, 123) for f in ("api_key", "base_url", "model", "client")]
    for field, bad in [*bad_types, (ap, "false"), (ap, 1)]:
        with pytest.raises(TypeError):
            _Adapter(**{"api_key": _SECRET, "base_url": "http://127.0.0.1:8232", field: bad})
    bad_values = {
        "api_key": ("sk-a\r\nX: 1", "sk-a\x00", "sk space", "sk-café"),
        "base_url": ("   ", "http://169.254.169.254"),
        "model": ("jev\n",),
        "timeout_seconds": (0, -1, True, float("nan"), float("inf"), float("-inf")),
        "cacheable_threshold": (1.5, -0.1, True, False, float("nan"), float("inf")),
    }
    for field, values in bad_values.items():
        for val in values:
            with pytest.raises(ValueError):
                _Adapter(**{"api_key": _SECRET, field: val})
    with pytest.raises(ValueError):
        _Adapter(api_key=_SECRET, base_url="http://127.0.0.1:8232", allow_private_endpoints=False)

    mock_base = "http://127.0.0.1:8232/openrouter"
    for url, expected_ep in (
        ("https://openrouter.ai/", "https://openrouter.ai/api/alpha/decisions"),
        ("https://openrouter.ai/api", "https://openrouter.ai/api/alpha/decisions"),
        ("https://openrouter.ai/api/", "https://openrouter.ai/api/alpha/decisions"),
        ("https://openrouter.ai/api/alpha/decisions/", "https://openrouter.ai/api/alpha/decisions"),
        ("http://127.0.0.1:8232/decisions", "http://127.0.0.1:8232/decisions"),
        ("http://127.0.0.1:8232/v1/decisions/", "http://127.0.0.1:8232/v1/decisions"),
        (mock_base, f"{mock_base}/api/alpha/decisions"),
        (f"{mock_base}/api", f"{mock_base}/api/alpha/decisions"),
        (f"{mock_base}/api/alpha/decisions", f"{mock_base}/api/alpha/decisions"),
    ):
        adapter = _Adapter(api_key=_SECRET, base_url=url)
        assert adapter.endpoint == expected_ep
        assert adapter.model == DEFAULT_JEV_MODEL and _SECRET not in repr(adapter)
        await adapter.aclose()

    def no_http(_: httpx.Request) -> httpx.Response:
        raise AssertionError("must reject before HTTP")

    async with _client(no_http) as http:
        adapter = _Adapter(api_key=_SECRET, client=http)
        for args, kw, exc in (
            ((123,), {}, TypeError),
            (("   ",), {}, ValueError),
            (("x" * (MAX_QUERY_CHARS + 1),), {}, ValueError),
            (("q",), {"operation": "crawl"}, ValueError),
            (("q",), {"policy": "bad"}, TypeError),
        ):
            with pytest.raises(exc):
                await adapter.classify(*args, **kw)


async def test_client_ownership_aclose_and_fail_open_health_check():
    owned = _Adapter(api_key=_SECRET)
    await owned.aclose()
    await owned.aclose()
    async with _client(lambda _: httpx.Response(200, json=_jev())) as shared:
        borrowed = _Adapter(api_key=_SECRET, client=shared)
        ext = _Adapter(api_key=_SECRET, client=shared)
        ok, msg = await borrowed.health_check()
        assert ok and "evergreen/encyclopedic" in msg and _SECRET not in msg
        await borrowed.aclose()
        await borrowed.aclose()
        assert not shared.is_closed
        with pytest.raises(RuntimeError):
            await borrowed.classify("France")
    for closed_adapter in (owned, ext):
        with pytest.raises(RuntimeError):
            await closed_adapter.classify("France")
        ok_c, msg_c = await closed_adapter.health_check()
        assert not ok_c and "closed" in msg_c and _SECRET not in msg_c

    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"boom {_SECRET}")

    for handler, token in (
        (lambda _: httpx.Response(401, text=f"denied {_SECRET}"), "HTTP 401"),
        (boom, "ConnectError"),
    ):
        async with _client(handler) as http:
            ok_f, msg_f = await _Adapter(api_key=_SECRET, client=http).health_check()
            assert not ok_f and token in msg_f and _SECRET not in msg_f


async def test_build_query_classifier_factory():
    build = build_query_classifier
    for backend, key in ((_B.HEURISTIC, _SECRET), (_B.SYSTEMONE_MOCK, _SECRET)):
        assert build(backend=backend, api_key=key) is None
    with pytest.raises(ValueError):
        build(backend=_B.SYSTEMONE_HTTP, api_key="\r\n")

    seen: list[httpx.Request] = []
    async with _client(lambda r: (seen.append(r), httpx.Response(200, json=_jev()))[1]) as http:
        for key in (None, "", "   "):
            keyless = build(
                backend=_B.SYSTEMONE_HTTP,
                base_url="http://127.0.0.1:8232/decisions",
                api_key=key,
                client=http,
            )
            assert isinstance(keyless, _Adapter)
            assert keyless.endpoint == "http://127.0.0.1:8232/decisions"
            res = await keyless.classify("what is python")
            assert res.category is _T.EVERGREEN and "authorization" not in seen[-1].headers

    clf = build(backend=_B.SYSTEMONE_HTTP, api_key=_SECRET)
    assert isinstance(clf, _Adapter) and clf.endpoint == "https://openrouter.ai/api/alpha/decisions"
    await clf.aclose()

    base = "http://127.0.0.1:8232/openrouter"
    async with _client(lambda _: httpx.Response(200, json=_jev())) as http:
        custom = build(
            backend=_B.SYSTEMONE_HTTP, base_url=base, model=_RESOLVED, api_key=_SECRET, client=http
        )
        assert isinstance(custom, _Adapter) and custom.model == _RESOLVED
        assert custom.endpoint == f"{base}/api/alpha/decisions"


async def test_gemini_decisions_adapter_classify_choice_and_security():
    g_secret = "AIzaSyTestSecretTokenDoNotLeak12345"
    expected_ep = (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    )
    for base, mdl in (
        ("https://generativelanguage.googleapis.com", "gemini-2.5-flash"),
        (DEFAULT_GEMINI_BASE_URL, "models/gemini-2.5-flash"),
        ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash"),
        ("https://generativelanguage.googleapis.com/v1beta/models", "gemini-2.5-flash"),
        (expected_ep, "gemini-2.5-flash"),
    ):
        assert _resolve_gemini_endpoint(base, mdl, allow_private=False) == (
            expected_ep,
            "gemini-2.5-flash",
        )
    for bad_model in ("", "../secret", "a/b", "bad?key=1", "model\r\n"):
        with pytest.raises(ValueError):
            _resolve_gemini_endpoint(DEFAULT_GEMINI_BASE_URL, bad_model, allow_private=False)
    with pytest.raises(ValueError):
        GeminiDecisionsAdapter(
            base_url="http://127.0.0.1:8202/gemini", allow_private_endpoints=False
        )

    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        body = json.loads(req.content)
        user_txt = body["contents"][0]["parts"][0]["text"]
        if (
            "choices" in body["generationConfig"]["responseSchema"]["properties"].get("choice", {})
            or '"choices"' in user_txt
        ):
            payload = {"choice": "NEWS", "confidence": 0.88}
        elif "ssn" in user_txt:
            payload = {
                "volatility": "evergreen",
                "cacheable": False,
                "cacheable_score": 0.05,
                "confidence": 0.99,
                "sub_category": "sensitive_or_pii",
            }
        elif "btc" in user_txt:
            payload = {
                "volatility": "realtime",
                "cacheable": True,
                "cacheable_score": 0.9,
                "confidence": 0.95,
                "sub_category": "finance_markets",
            }
        else:
            payload = {
                "volatility": "evergreen",
                "cacheable": True,
                "confidence": 0.94,
                "sub_category": "encyclopedic",
            }
        parts = [{"thought": True, "text": "thinking..."}, {"text": json.dumps(payload)}]
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": parts}}],
                "modelVersion": "models/gemini-2.5-flash",
            },
        )

    async with _client(handler) as http:
        clf = build_query_classifier(backend=_B.GEMINI, api_key=g_secret, client=http)
        assert isinstance(clf, GeminiDecisionsAdapter) and isinstance(clf, QueryClassifierAdapter)
        assert g_secret not in repr(clf) and clf.model == DEFAULT_GEMINI_DECISIONS_MODEL

        ev = await clf.classify("what is quicksort", policy=_POLICIES["ever"])
        assert isinstance(ev, RemoteClassificationResult) and ev.source is _B.GEMINI
        assert (ev.category, ev.sub_category, ev.recommended_ttl_seconds, ev.cacheable) == (
            _T.EVERGREEN,
            "encyclopedic",
            86400,
            True,
        )
        assert ev.cacheable_score == 1.0 and ev.model == "gemini-2.5-flash"
        assert seen[-1].headers["x-goog-api-key"] == g_secret
        assert "authorization" not in seen[-1].headers and g_secret not in str(seen[-1].url)
        gcfg = json.loads(seen[-1].content)["generationConfig"]
        assert gcfg["maxOutputTokens"] == 1024 and gcfg["thinkingConfig"] == {"thinkingBudget": 0}
        assert "[0.0, 1.0]" in json.dumps(json.loads(seen[-1].content)["systemInstruction"])

        for mdl, expected_tc in (
            ("gemini-3-flash-preview", {"thinkingLevel": "minimal"}),
            ("gemini-2.0-flash", None),
        ):
            sub_clf = GeminiDecisionsAdapter(api_key=g_secret, model=mdl, client=http)
            await sub_clf.classify("what is quicksort", policy=_POLICIES["ever"])
            sub_cfg = json.loads(seen[-1].content)["generationConfig"]
            assert (
                sub_cfg["maxOutputTokens"] == 1024 and sub_cfg.get("thinkingConfig") == expected_tc
            )

        rt = await clf.classify("btc price now", policy=_POLICIES["hi"], operation="fetch")
        assert rt.category is _T.REALTIME and rt.recommended_ttl_seconds == 0 and not rt.cacheable

        pii = await clf.classify("my ssn 123-45-6789", policy=_POLICIES["hi"])
        assert pii.sub_category == "sensitive_or_pii" and not pii.cacheable

        chosen, conf, ver = await clf.decide_choice("breaking headlines", ["web", "news"])
        assert (chosen, conf, ver) == ("news", 0.88, "gemini-2.5-flash")

        ok, detail = await clf.health_check()
        assert ok is True and "ready" in detail and g_secret not in detail
        await clf.aclose()
        assert not http.is_closed
        with pytest.raises(RuntimeError):
            await clf.classify("after close")


async def test_gemini_decisions_adapter_fail_closed_errors():
    g_secret = "AIzaSySecretErrorCheck99999"

    def _gem_resp(obj: dict[str, object]) -> httpx.Response:
        return httpx.Response(
            200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(obj)}]}}]}
        )

    class _Stream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self):
            for c in self._chunks:
                yield c

    stream_ok = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "volatility": "evergreen",
                                        "cacheable": True,
                                        "confidence": 0.9,
                                        "sub_category": "encyclopedic",
                                    }
                                )
                            }
                        ]
                    }
                }
            ]
        }
    ).encode()
    async with _client(
        lambda _: httpx.Response(200, stream=_Stream([stream_ok[:16], stream_ok[16:]]))
    ) as http:
        res_s = await GeminiDecisionsAdapter(api_key=g_secret, client=http).classify("what is pi")
        assert res_s.category is _T.EVERGREEN and res_s.cacheable is True

    bad_responses = [
        httpx.Response(302, headers={"location": "https://evil.example"}),
        httpx.Response(200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(b"{}")),
        httpx.Response(200, headers={"content-length": str(300 * 1024)}, stream=_Stream([b"{}"])),
        httpx.Response(
            200, stream=_Stream([b"{" + b" " * (150 * 1024), b" " * (150 * 1024) + b"}"])
        ),
        httpx.Response(200, content=b"{" + b" " * (300 * 1024) + b"}"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"candidates": []}),
        httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "not-json"}]}}]}),
        _gem_resp(
            {
                "volatility": "bogus",
                "cacheable": True,
                "confidence": 0.9,
                "sub_category": "encyclopedic",
            }
        ),
        _gem_resp(
            {
                "volatility": "evergreen",
                "cacheable": "yes",
                "confidence": 0.9,
                "sub_category": "encyclopedic",
            }
        ),
    ]
    for resp in bad_responses:
        async with _client(lambda _, r=resp: r) as http:
            adapter = GeminiDecisionsAdapter(api_key=g_secret, client=http)
            with pytest.raises(ValueError):
                await adapter.classify("what is python")

    async with _client(
        lambda _: httpx.Response(302, headers={"location": "https://evil.example"})
    ) as http:
        adapter = GeminiDecisionsAdapter(api_key=g_secret, client=http)
        with pytest.raises(ValueError, match="Gemini decisions unexpected redirect"):
            await adapter.classify("what is python")

    pinned = GeminiDecisionsAdapter(api_key=g_secret, allow_private_endpoints=False)
    try:
        assert pinned._client._trust_env is False
        assert type(pinned._client._transport._pool._network_backend).__name__ == (
            "PinnedAsyncNetworkBackend"
        )
    finally:
        await pinned.aclose()

    async with _client(lambda _: httpx.Response(401, text=f"denied {g_secret}")) as http:
        adapter = GeminiDecisionsAdapter(api_key=g_secret, client=http)
        ok, msg = await adapter.health_check()
        assert ok is False and "HTTP 401" in msg and g_secret not in msg
        with pytest.raises(ValueError):
            await adapter.decide_choice("q", [])
