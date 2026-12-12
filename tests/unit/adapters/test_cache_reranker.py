"""Offline unit tests for cache reranker adapters, symmetric equivalence, and isolation."""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable

import httpx
import pytest

from polyweb.adapters import cache_reranker as cr
from polyweb.models.cache import RerankBackendKind

R = httpx.Response
Adapter = cr.HttpRerankerAdapter
TEI, COHERE = RerankBackendKind.TEI, RerankBackendKind.COHERE_V2


def _client(fn: Callable[[httpx.Request], R], **kw: object) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(fn), **kw)


def _raises(exc: type[BaseException], fn: Callable[..., object], *a: object, **kw: object) -> str:
    with pytest.raises(exc) as info:
        fn(*a, **kw)
    return str(info.value)


async def _araises(exc: type[BaseException], coro: Awaitable[object]) -> str:
    with pytest.raises(exc) as info:
        await coro
    return str(info.value)


async def test_constructor_validation_url_resolution_and_factory() -> None:
    secret = "sk-rerank-secret"
    url_cases = (
        ("http://127.0.0.1:8082/", None, TEI, "http://127.0.0.1:8082/rerank"),
        ("http://127.0.0.1:8082/rerank/", None, TEI, "http://127.0.0.1:8082/rerank"),
        ("https://r.io/proxy/", None, TEI, "https://r.io/proxy/rerank"),
        ("https://r.io/proxy/rerank", None, TEI, "https://r.io/proxy/rerank"),
        ("http://rerank", None, TEI, "http://rerank/rerank"),
        ("http://v2", None, TEI, "http://v2/rerank"),
        ("https://r.io/v2", None, COHERE, "https://r.io/v2/rerank"),
        ("https://r.io/proxy/v2/rerank/", None, COHERE, "https://r.io/proxy/v2/rerank"),
        ("https://r.io/proxy", COHERE, COHERE, "https://r.io/proxy/v2/rerank"),
        ("https://r.io/proxy/rerank", COHERE, COHERE, "https://r.io/proxy/rerank"),
        ("https://r.io/proxy/v2", TEI, TEI, "https://r.io/proxy/v2/rerank"),
    )
    async with _client(lambda _req: R(200, json=[])) as shared:
        for raw_url, backend, exp_kind, exp_url in url_cases:
            ad = Adapter(raw_url, backend=backend, model="  m1  ", api_key=secret, client=shared)
            assert isinstance(ad, cr.RerankerAdapter)
            assert ad.backend is exp_kind and ad.endpoint_url == exp_url and ad.model == "m1"
            assert ad.base_url == raw_url.rstrip("/") and secret not in repr(ad)
            assert "has_api_key=True" in repr(ad)
        _raises(TypeError, Adapter, 123)
        bad_t = {"allow_private_endpoints": 1, "backend": "tei", "model": 123, "api_key": 123}
        for k, v in (*bad_t.items(), ("timeout_seconds", True), ("client", "not-a-client")):
            _raises(TypeError, Adapter, "https://r.io", **{k: v})
        for bad_u in ("   ", "http://169.254.169.254/latest"):
            _raises(ValueError, Adapter, bad_u)
        _raises(ValueError, Adapter, "http://127.0.0.1:8082", allow_private_endpoints=False)
        bad_v = (
            ("backend", RerankBackendKind.NONE),
            ("model", "   "),
            ("api_key", "sk\r\nX-Evil: 1"),
            ("api_key", "sk space"),
            ("timeout_seconds", 0.0),
        )
        for k, v in bad_v:
            _raises(ValueError, Adapter, "https://r.io", **{k: v})
        _raises(TypeError, cr.build_reranker_adapter, backend="tei", base_url="https://r.io")
        _raises(TypeError, cr.build_reranker_adapter, backend=TEI, base_url=123)
        for kind, url in ((RerankBackendKind.NONE, "https://r.io"), (TEI, None), (TEI, "   ")):
            assert cr.build_reranker_adapter(backend=kind, base_url=url) is None
        built = cr.build_reranker_adapter(
            backend=COHERE, base_url="https://r.io/proxy", client=shared
        )
        assert isinstance(built, Adapter) and built.endpoint_url == "https://r.io/proxy/v2/rerank"


async def test_tei_and_cohere_rerank_ordering_clamping_and_isolation() -> None:
    seen: list[tuple[str, dict[str, str], object, dict[str, object]]] = []

    def handler(req: httpx.Request) -> R:
        body = json.loads(req.content)
        seen.append((str(req.url), dict(req.headers), req.extensions["timeout"], body))
        if req.url.path.endswith("/v2/rerank"):
            n = len(body["documents"])
            items = [
                {"index": i, "relevance_score": 0.14 if i else 0.88} for i in reversed(range(n))
            ]
            return R(200, json={"results": items})
        if body["query"] == "clamp-check":
            raw = b'[{"index":2,"score":1.5},{"index":0,"score":-0.0},{"index":1,"score":-2.5}]'
            return R(200, content=raw)
        n = len(body["texts"])
        return R(200, json=[{"index": i, "score": 0.03 if i else 0.96} for i in reversed(range(n))])

    t_half = httpx.Timeout(0.5).as_dict()
    hostile: dict[str, object] = {
        "base_url": "https://wrong.invalid",
        "headers": {"Authorization": "Bearer leaked", "X-Other": "secret"},
        "cookies": {"session": "secret-cookie"},
        "auth": ("other", "pass"),
        "timeout": None,
        "follow_redirects": True,
    }
    async with _client(handler, **hostile) as client:
        tei = Adapter(
            "https://r.io/proxy", api_key="  sk-tei  ", timeout_seconds=0.5, client=client
        )
        assert await tei.rerank("q", []) == [] and await tei.rerank("q", ()) == [] and not seen
        assert await tei.rerank("q", ["a", "b"]) == pytest.approx([0.96, 0.03])
        url, hdrs, ext_to, payload = seen[-1]
        assert url == "https://r.io/proxy/rerank" and ext_to == t_half
        assert hdrs["authorization"] == "Bearer sk-tei" and not ({"x-other", "cookie"} & set(hdrs))
        assert payload == {"query": "q", "texts": ["a", "b"], "truncate": True, "raw_scores": False}
        clamped = await tei.rerank("clamp-check", ["z", "neg", "hi"])
        assert clamped == [0.0, 0.0, 1.0] and math.copysign(1.0, clamped[0]) == 1.0
        ok, msg = await tei.health_check()
        assert ok is True and "backend=tei" in msg and "model=default" in msg
        no_key = Adapter("https://r.io/proxy/rerank", timeout_seconds=0.5, client=client)
        assert await no_key.rerank("q", ["a"]) == pytest.approx([0.96])
        assert "authorization" not in seen[-1][1]
        co_m = Adapter(
            "https://r.io/proxy",
            backend=COHERE,
            model="rerank-v3.5",
            api_key="sk-co",
            client=client,
        )
        assert await co_m.rerank("q", ["a", "b"]) == pytest.approx([0.88, 0.14])
        co_url, co_hdrs, _, co_body = seen[-1]
        assert co_url == "https://r.io/proxy/v2/rerank"
        assert co_hdrs["authorization"] == "Bearer sk-co"
        assert co_body == {
            "query": "q",
            "documents": ["a", "b"],
            "top_n": 2,
            "model": "rerank-v3.5",
        }
        ok_co, msg_co = await co_m.health_check()
        assert ok_co is True and "backend=cohere_v2" in msg_co and "model=rerank-v3.5" in msg_co
        co_bare = Adapter("https://r.io/v2/rerank", timeout_seconds=0.5, client=client)
        assert await co_bare.rerank("q", ["only"]) == pytest.approx([0.88])
        assert "model" not in seen[-1][3]


async def test_score_equivalence_is_symmetric_minimum_and_validates_inputs() -> None:
    calls: list[tuple[str, tuple[str, ...]]] = []
    scores = {
        ("short", "specific"): "0.98",
        ("specific", "short"): "0.22",
        ("alpha", "beta"): "0.31",
        ("beta", "alpha"): "0.95",
        ("zero", "pos"): "-0.0",
        ("pos", "zero"): "0.77",
    }

    def handler(req: httpx.Request) -> R:
        body = json.loads(req.content)
        q, texts = body["query"], tuple(body["texts"])
        calls.append((q, texts))
        return R(200, content=f'[{{"index": 0, "score": {scores[(q, texts[0])]}}}]'.encode())

    async with _client(handler) as client:
        ad = Adapter("http://127.0.0.1:8082", client=client)
        for a, b in ((123, "ok"), ("ok", None)):
            await _araises(TypeError, ad.score_equivalence(a, b))
        for a, b in (("  ", "ok"), ("ok", "")):
            await _araises(ValueError, ad.score_equivalence(a, b))
        assert not calls
        assert await ad.score_equivalence("short", "specific") == pytest.approx(0.22)
        assert set(calls[-2:]) == {("short", ("specific",)), ("specific", ("short",))}
        assert await ad.score_equivalence("alpha", "beta") == pytest.approx(0.31)
        zero_eq = await ad.score_equivalence("zero", "pos")
        assert zero_eq == 0.0 and math.copysign(1.0, zero_eq) == 1.0


async def test_strict_input_and_response_validation() -> None:
    state: dict[str, R] = {"resp": R(200, json=[])}
    hits = 0

    def handler(_req: httpx.Request) -> R:
        nonlocal hits
        hits += 1
        return state["resp"]

    def _pair(first: object) -> R:
        return R(200, json=[first, {"index": 1, "score": 0.4}])

    async with _client(handler) as client:
        tei = Adapter("https://r.io", backend=TEI, client=client)
        cohere = Adapter("https://r.io", backend=COHERE, client=client)
        for bad_q in (123, None):
            await _araises(TypeError, tei.rerank(bad_q, []))
        for bad_q in ("", " \t "):
            await _araises(ValueError, tei.rerank(bad_q, []))
        row1 = ("abc", b"a", bytearray(b"a"), memoryview(b"a"), {"a"}, frozenset({"a"}))
        row2 = ({"a": "b"}, 123, (x for x in ["a"]), ["ok", 123])
        for docs in (*row1, *row2):
            await _araises(TypeError, tei.rerank("q", docs))
        assert hits == 0
        raw_bad = [
            R(200, content=f'[{{"index":0,"score":{s}}},{{"index":1,"score":0.4}}]'.encode())
            for s in ("NaN", "Infinity", "-Infinity", "9" * 400)
        ]
        item1 = ("bad", {"score": 0.5}, {"index": "0", "score": 0.5}, {"index": True, "score": 0.5})
        item2 = (
            {"index": -1, "score": 0.5},
            {"index": 2, "score": 0.5},
            {"index": 0, "relevance_score": 0.5},
            {"index": 0, "score": True},
            {"index": 0, "score": "0.5"},
        )
        tei_bad = (
            R(200, text="<html>bad</html>"),
            R(200, content=b"\x80\x81"),
            R(200, json={}),
            R(200, json={"results": [{"index": 0, "score": 0.5}, {"index": 1, "score": 0.4}]}),
            R(200, json=[{"index": 0, "score": 0.5}]),
            R(200, json=[{"index": 0, "score": 0.5}, {"index": 0, "score": 0.4}]),
            *(_pair(item) for item in (*item1, *item2)),
            *raw_bad,
        )
        for resp in tei_bad:
            state["resp"] = resp
            await _araises(ValueError, tei.rerank("q", ["a", "b"]))
        cohere_bad = (
            R(200, json=[{"index": 0, "relevance_score": 0.5}]),
            R(200, json={}),
            R(200, json={"results": "bad"}),
            R(200, json={"results": [{"index": 0, "score": 0.5}]}),
        )
        for resp in cohere_bad:
            state["resp"] = resp
            await _araises(ValueError, cohere.rerank("q", ["a"]))


async def test_redirect_blocking_and_fail_open_health_check_redaction() -> None:
    secret, loc = "sk-super-secret-token", {"Location": "http://169.254.169.254/latest"}
    state: dict[str, object] = {"resp": R(302, headers=loc), "exc": None}

    def handler(_req: httpx.Request) -> R:
        if isinstance(state["exc"], Exception):
            raise state["exc"]
        assert isinstance(state["resp"], R)
        return state["resp"]

    async with _client(handler, follow_redirects=True) as client:
        ad = Adapter("https://r.io", api_key=secret, timeout_seconds=0.5, client=client)
        await _araises(httpx.HTTPStatusError, ad.rerank("q", ["a"]))
        assert await ad.health_check() == (False, "Reranker endpoint error (HTTP 302)")
        state["resp"] = R(503, text=f"upstream {secret} failed")
        assert await ad.health_check() == (False, "Reranker endpoint error (HTTP 503)")
        state["resp"] = R(200, text="not-json")
        assert await ad.health_check() == (False, "Reranker endpoint unavailable (ValueError)")
        excs = (
            httpx.ConnectError(f"boom {secret}"),
            OSError("/etc/secret.sock"),
            RuntimeError(f"leak {secret}"),
        )
        for exc in excs:
            state["exc"] = exc
            ok, detail = await ad.health_check()
            assert (ok, detail) == (False, f"Reranker endpoint unavailable ({type(exc).__name__})")
            assert secret not in detail and "/etc/secret" not in detail


async def test_owned_and_borrowed_client_lifecycle() -> None:
    shared = _client(lambda _req: R(200, json=[{"index": 0, "score": 0.9}]))
    owned = Adapter("https://r.io", timeout_seconds=2.0)
    borrowed, ext = Adapter("https://r.io", client=shared), Adapter("https://r.io", client=shared)
    for ad in (owned, borrowed):
        await ad.aclose()
        await ad.aclose()
    assert shared.is_closed is False and await ext.rerank("q", ["a"]) == pytest.approx([0.9])
    for ad in (owned, borrowed):
        await _araises(RuntimeError, ad.rerank("q", []))
        await _araises(RuntimeError, ad.rerank("q", ["a"]))
        await _araises(RuntimeError, ad.score_equivalence("a", "b"))
        assert await ad.health_check() == (False, "adapter closed")
    await shared.aclose()
    await _araises(RuntimeError, ext.rerank("q", ["a"]))
    await _araises(RuntimeError, ext.score_equivalence("a", "b"))
    assert await ext.health_check() == (False, "adapter closed")
