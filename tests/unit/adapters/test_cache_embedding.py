"""Unit tests for cache embedding adapters, shared boundary validators, and ARCH-06 safety."""

from __future__ import annotations

import asyncio
import json
import numbers
import sys
import threading
import time
import types
from collections.abc import Awaitable, Callable, Sequence
from fractions import Fraction

import httpx
import pytest

from polyweb.adapters import cache_embedding as ce
from polyweb.models.cache import EmbeddingBackendKind
from polyweb.services.cache_policy import embedding_fingerprint

R, NS = httpx.Response, types.SimpleNamespace
OAI, FE = ce.OpenAICompatibleEmbeddingAdapter, ce.FastEmbedAdapter


class _FakeFloat32:
    def __init__(self, value: float) -> None:
        self._value = float(value)

    def __float__(self) -> float:
        return self._value


numbers.Real.register(_FakeFloat32)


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


def test_boundary_validators_and_fingerprint() -> None:
    vals = (None, "", "   ", "  sk-1  ")
    assert [ce.validate_cache_api_key(v) for v in vals] == [None, None, None, "sk-1"]
    _raises(TypeError, ce.validate_cache_api_key, 123)
    for bad_key in ("a\r\nb", "a\nb", "a\x00b", "a\x7fb", "key-\u00e9", "sk abc", "  sk  a  "):
        err = _raises(ValueError, ce.validate_cache_api_key, bad_key)
        assert bad_key not in err and ("printable ASCII" in err or "whitespace" in err)
    assert [ce.validate_cache_timeout(v) for v in (2.5, 3, Fraction(3, 2))] == [2.5, 3.0, 1.5]
    for bad_t in (True, False, "5", None):
        _raises(TypeError, ce.validate_cache_timeout, bad_t)
    for bad_tv in (0, -1.0, float("nan"), float("inf"), float("-inf"), 10**400):
        _raises(ValueError, ce.validate_cache_timeout, bad_tv)
    assert ce.validate_cache_base_url("https://e.io/proxy/") == "https://e.io/proxy"
    assert ce.validate_cache_base_url("http://127.0.0.1:8081/") == "http://127.0.0.1:8081"
    for bad_u, kw in (("https://e.io", {"allow_private": 1}), (123, {})):
        _raises(TypeError, ce.validate_cache_base_url, bad_u, **kw)
    for bad_u in ("   ", "http://169.254.169.254/latest", "http://user:pass@e.io"):
        _raises(ValueError, ce.validate_cache_base_url, bad_u)
    _raises(ValueError, ce.validate_cache_base_url, "http://127.0.0.1:8081", allow_private=False)
    empty_hdr = {"Content-Type": "application/json"}
    assert [ce.build_cache_json_headers(k) for k in (None, "", "   ")] == [empty_hdr] * 3
    assert ce.build_cache_json_headers("  tok  ")["Authorization"] == "Bearer tok"
    for bad_hdr in ("sk\r\nX-Evil: 1", "sk bad"):
        _raises(ValueError, ce.build_cache_json_headers, bad_hdr)
    _raises(TypeError, ce.build_cache_json_headers, 123)
    _raises(TypeError, ce.resolve_cache_http_client, 5.0, "not-a-client")
    fp_known = ce.compute_embedding_fingerprint("jina-v2", dimensions=512)
    assert fp_known == embedding_fingerprint(model_id="jina-v2", dimensions=512)
    fp_auto = ce.compute_embedding_fingerprint(" jina-v2 ")
    assert len(fp_auto) == 16 and fp_auto != fp_known
    for args, kw in (((123,), {}), ((None,), {}), (("m",), {"dimensions": True})):
        _raises(TypeError, ce.compute_embedding_fingerprint, *args, **kw)
    for args, kw in ((("   ",), {}), (("m",), {"dimensions": 0}), (("m",), {"dimensions": 16_385})):
        _raises(ValueError, ce.compute_embedding_fingerprint, *args, **kw)


def test_validate_embedding_vector_single_pass_and_rejections() -> None:
    gen = (x for x in (_FakeFloat32(3.0), Fraction(4, 1)))
    assert ce.validate_embedding_vector(gen, expected_dimensions=2) == pytest.approx([0.6, 0.8])
    assert ce.validate_embedding_vector([3, 4]) == pytest.approx([0.6, 0.8])
    row1 = ("12", b"12", bytearray(b"12"), memoryview(b"12"), {"a": 1.0}, {3.0, 4.0}, None, 42, [])
    row2 = (frozenset({3.0, 4.0}), [True, 1.0], ["1.0", 2.0], [1.0, float("nan")], [float("inf")])
    row3 = ([float("-inf")], [10**400, 1.0], [1e200, 0.0], [0.0, 0.0], [1e-20, 0.0])
    for bad_vec in (*row1, *row2, *row3, [1.0] * (ce.MAX_EMBEDDING_DIMENSIONS + 1)):
        _raises(ValueError, ce.validate_embedding_vector, bad_vec)
    assert "dims" in _raises(
        ValueError, ce.validate_embedding_vector, [3, 4], expected_dimensions=3
    )
    _raises(TypeError, ce.validate_embedding_vector, [3.0, 4.0], expected_dimensions=True)


async def test_openai_adapter_round_trip_url_prefixes_and_tei_fallback() -> None:
    seen: list[tuple[str, str | None, object, dict[str, object]]] = []

    def handler(req: httpx.Request) -> R:
        body = json.loads(req.content)
        row = (req.url.path, req.headers.get("Authorization"), req.extensions["timeout"], body)
        seen.append(row)
        if req.url.path == "/proxy/v1/embeddings" and body.get("input") == ["fallback-check"]:
            return R(404)
        if req.url.path.endswith("/embed"):
            return R(200, json=[[3.0, 4.0] for _ in body["inputs"]])
        items = [
            {"index": i, "embedding": [0.0, 5.0] if i else [3.0, 4.0]}
            for i in reversed(range(len(body["input"])))
        ]
        return R(200, json={"data": items})

    t_half, t_qtr = httpx.Timeout(0.5).as_dict(), httpx.Timeout(0.25).as_dict()
    async with _client(handler, follow_redirects=True, timeout=30.0, auth=("u", "p")) as client:
        oai_cfg = {"model": "jina-v2", "api_key": "  sk-99  ", "dimensions": 2}
        oai = OAI("https://e.io/proxy/", timeout_seconds=0.5, client=client, **oai_cfg)
        assert isinstance(oai, ce.EmbeddingAdapter) and oai.base_url == "https://e.io/proxy"
        assert oai.model == "jina-v2" and oai.dimensions == 2 and "sk-99" not in repr(oai)
        assert oai.fingerprint == embedding_fingerprint(model_id="jina-v2", dimensions=2)
        assert await oai.embed([]) == []
        assert await oai.embed(["a", "b"]) == [pytest.approx([0.6, 0.8]), pytest.approx([0.0, 1.0])]
        req_body = {"input": ["a", "b"], "model": "jina-v2", "dimensions": 2}
        assert seen[-1] == ("/proxy/v1/embeddings", "Bearer sk-99", t_half, req_body)
        assert await oai.embed_one("solo") == pytest.approx([0.6, 0.8])
        ok, detail = await oai.health_check()
        assert ok is True and "jina-v2" in detail and "dims=2" in detail
        fb = OAI("https://e.io/proxy/v1", api_key="sk-fb", timeout_seconds=0.5, client=client)
        assert fb.dimensions is None and len(fb.fingerprint) == 16
        assert await fb.embed(["fallback-check"]) == [pytest.approx([0.6, 0.8])]
        assert [r[:3] for r in seen[-2:]] == [
            ("/proxy/v1/embeddings", "Bearer sk-fb", t_half),
            ("/proxy/embed", "Bearer sk-fb", t_half),
        ]
        assert fb.dimensions == 2
        assert fb.fingerprint == embedding_fingerprint(model_id="default", dimensions=2)
        assert await fb.embed(["cached-tei"]) == [pytest.approx([0.6, 0.8])]
        assert seen[-1][:3] == ("/proxy/embed", "Bearer sk-fb", t_half)
        for base, expected_path in (
            ("https://e.io/proxy/v1/embeddings", "/proxy/v1/embeddings"),
            ("https://e.io/proxy/embeddings", "/proxy/embeddings"),
            ("https://e.io/proxy/embed", "/proxy/embed"),
            ("http://embed", "/v1/embeddings"),
        ):
            ad = OAI(base, timeout_seconds=0.25, client=client)
            assert await ad.embed(["ping"]) == [pytest.approx([0.6, 0.8])]
            assert seen[-1][:3] == (expected_path, None, t_qtr)


async def test_openai_adapter_strict_validation_and_redirect_blocking() -> None:
    secret, loc = "sk-super-secret-token", {"Location": "http://169.254.169.254/latest"}
    state: dict[str, object] = {"resp": R(200, json={"data": []}), "exc": None, "timeout": None}

    def handler(req: httpx.Request) -> R:
        state["timeout"] = req.extensions["timeout"]
        if isinstance(state["exc"], Exception):
            raise state["exc"]
        if state["resp"] == "302":
            return R(302, headers=loc)
        if state["resp"] == "fb-302":
            return R(404) if req.url.path.endswith("/embeddings") else R(302, headers=loc)
        assert isinstance(state["resp"], R)
        return state["resp"]

    def _d(*items: object) -> R:
        return R(200, json={"data": list(items)})

    async with _client(handler, follow_redirects=True, timeout=None, auth=("u", "p")) as client:
        ad = OAI("https://e.io", api_key=secret, timeout_seconds=0.5, client=client)
        tei = OAI("https://e.io/embed", timeout_seconds=0.5, client=client)
        for bad_t in ("abc", b"abc", bytearray(b"a"), memoryview(b"a"), {"a"}, [123]):
            await _araises(TypeError, ad.embed(bad_t))
        await _araises(TypeError, ad.embed_one(123))
        state["resp"] = "302"
        for target in (ad, tei):
            await _araises(httpx.HTTPStatusError, target.embed(["probe"]))
            assert state["timeout"] == httpx.Timeout(0.5).as_dict()
        state["resp"] = "fb-302"
        await _araises(httpx.HTTPStatusError, ad.embed(["probe"]))
        assert await ad.health_check() == (False, "Embedding endpoint error (HTTP 302)")
        v = [1.0, 0.0]
        for resp in (
            R(200, text="<html>not json</html>"),
            R(200, json=[]),
            _d(),
            _d("bad", "x"),
            _d({"index": True, "embedding": v}, {"index": 1, "embedding": v}),
            _d({"index": 2, "embedding": v}, {"index": 0, "embedding": v}),
            _d({"index": 0, "embedding": v}, {"index": 0, "embedding": v}),
            _d({"index": 0, "embedding": [3, 4]}, {"index": 1, "embedding": [1, 0, 0]}),
        ):
            state["resp"] = resp
            await _araises(ValueError, ad.embed(["a", "b"]))
        assert ad.dimensions is None
        for bad_tei in (R(200, json={"not": "list"}), R(200, json=[[1.0, 0.0]])):
            state["resp"] = bad_tei
            await _araises(ValueError, tei.embed(["a", "b"]))
        state["exc"] = httpx.ConnectError(f"boom {secret}")
        assert await ad.health_check() == (False, "Embedding endpoint unavailable (ConnectError)")


async def test_openai_adapter_owned_and_borrowed_lifecycle() -> None:
    c, owns, to = ce.resolve_cache_http_client(2.0, None)
    assert owns is True and not c.follow_redirects and to == httpx.Timeout(2.0)
    await c.aclose()
    shared = _client(lambda _req: R(200, json={"data": [{"index": 0, "embedding": [1.0, 0.0]}]}))
    owned = OAI("https://e.io", timeout_seconds=2.0)
    borrowed, ext = OAI("https://e.io", client=shared), OAI("https://e.io", client=shared)
    for ad in (owned, borrowed):
        await ad.aclose()
        await ad.aclose()
    assert shared.is_closed is False
    for ad, args in ((owned, []), (borrowed, ["x"])):
        await _araises(RuntimeError, ad.embed(args))
        assert await ad.health_check() == (False, "adapter closed")
    await shared.aclose()
    await _araises(RuntimeError, ext.embed(["x"]))
    assert await ext.health_check() == (False, "adapter closed")


async def test_openai_adapter_explicit_backend_and_mrl_strict_dimensions() -> None:
    seen: list[tuple[str, dict[str, object]]] = []
    mode: dict[str, str] = {"kind": "mrl"}

    def handler(req: httpx.Request) -> R:
        body = json.loads(req.content)
        seen.append((req.url.path, body))
        if mode["kind"] == "404":
            return R(404)
        if req.url.path.endswith("/embed"):
            return R(200, json=[[1.0, 0.0, 0.0, 0.0] for _ in body["inputs"]])
        dim = int(body["dimensions"]) if mode["kind"] == "mrl" and "dimensions" in body else 4
        vec = [1.0] + [0.0] * (dim - 1)
        return R(
            200, json={"data": [{"index": i, "embedding": vec} for i in range(len(body["input"]))]}
        )

    _raises(TypeError, OAI, "https://e.io", backend="openai_compat")
    _raises(TypeError, OAI, "https://e.io", strict_dimensions=1)
    for bad_b in (EmbeddingBackendKind.NONE, EmbeddingBackendKind.FASTEMBED):
        _raises(ValueError, OAI, "https://e.io", backend=bad_b)

    async with _client(handler) as client:
        # Explicit OPENAI_COMPAT: strict /v1/embeddings, no silent fallback to TEI /embed on 404.
        strict_oai = OAI(
            "https://e.io/embed",
            model="baai/bge-m3",
            dimensions=2,
            backend=EmbeddingBackendKind.OPENAI_COMPAT,
            client=client,
        )
        assert strict_oai.backend is EmbeddingBackendKind.OPENAI_COMPAT
        mode["kind"] = "404"
        await _araises(httpx.HTTPStatusError, strict_oai.embed(["probe"]))
        assert seen[-1][0] == "/v1/embeddings" and len(seen) == 1

        # Explicit TEI: prefers /embed unless URL ends with /v1/embeddings or /embeddings.
        mode["kind"] = "mrl"
        tei_root = OAI("http://127.0.0.1:8081", backend=EmbeddingBackendKind.TEI, client=client)
        assert len(await tei_root.embed_one("hi")) == 4 and seen[-1][0] == "/embed"
        tei_oai_url = OAI(
            "http://127.0.0.1:8081/v1/embeddings",
            dimensions=2,
            backend=EmbeddingBackendKind.TEI,
            client=client,
        )
        assert len(await tei_oai_url.embed_one("hi")) == 2 and seen[-1][0] == "/v1/embeddings"

        # strict_dimensions=False sends "dimensions" for MRL and detects non-MRL mismatch.
        mrl_probe = OAI(
            "https://openrouter.ai/api/v1",
            model="baai/bge-m3",
            dimensions=2,
            backend=EmbeddingBackendKind.OPENAI_COMPAT,
            strict_dimensions=False,
            client=client,
        )
        assert mrl_probe.dimensions is None
        ok_mrl, _ = await mrl_probe.health_check()
        assert ok_mrl is True and mrl_probe.dimensions == 2
        assert seen[-1] == (
            "/api/v1/embeddings",
            {"input": ["polyweb cache health probe"], "model": "baai/bge-m3", "dimensions": 2},
        )

        mode["kind"] = "non-mrl"
        non_mrl_probe = OAI(
            "https://e.io/v1",
            model="fixed-4d",
            dimensions=2,
            backend=EmbeddingBackendKind.OPENAI_COMPAT,
            strict_dimensions=False,
            client=client,
        )
        ok_nm, _ = await non_mrl_probe.health_check()
        assert ok_nm is True and non_mrl_probe.dimensions == 4
        assert seen[-1][1]["dimensions"] == 2


async def test_fastembed_adapter_lazy_load_import_errors_and_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _set_mod(mod: object) -> None:
        monkeypatch.setitem(sys.modules, "fastembed", mod)

    def _te(val: object) -> NS:
        return NS(TextEmbedding=lambda **_: val)

    _raises(TypeError, FE, model_factory=123)
    transitive = NS(TextEmbedding=lambda **_: (_ for _ in ()).throw(ImportError("onnxruntime")))
    for mod in (None, transitive):
        _set_mod(mod)
        m = FE()
        assert isinstance(m, ce.EmbeddingAdapter) and m.model == ce.DEFAULT_FASTEMBED_MODEL
        assert m.dimensions is None and "closed=False" in repr(m) and await m.embed([]) == []
        assert "not installed" in await _araises(RuntimeError, m.embed(["hi"]))
        assert await m.health_check() == (False, "FastEmbed unavailable (RuntimeError)")
    for mod in (NS(), _te(object()), _te(NS(embed=123))):
        _set_mod(mod)
        assert "valid embedding model" in await _araises(RuntimeError, FE().embed(["hi"]))
    for exc in (ImportError("onnxruntime"), OSError("/secret.onnx")):
        err_ad = FE(model_factory=lambda _n, e=exc: (_ for _ in ()).throw(e))
        exp = (False, f"FastEmbed unavailable ({type(exc).__name__})")
        assert await err_ad.health_check() == exp
    fake_vec = [_FakeFloat32(3.0), _FakeFloat32(4.0)]
    model_obj = NS(embed=lambda docs: [fake_vec for _ in docs])
    seq: list[object] = [object(), NS(embed=123), model_obj]
    recover = FE(model_factory=lambda _n: seq.pop(0))
    await _araises(TypeError, recover.embed(["hi"]))
    assert await recover.health_check() == (False, "FastEmbed unavailable (TypeError)")
    assert await recover.embed(["recovered"]) == [pytest.approx([0.6, 0.8])]
    loads: list[str] = []
    _set_mod(NS(TextEmbedding=lambda *, model_name: (loads.append(model_name), model_obj)[1]))
    ad = FE(model="custom/bge-tiny")
    assert await ad.embed_one("hello") == pytest.approx([0.6, 0.8])
    assert await ad.embed(["a", "b"]) == [pytest.approx([0.6, 0.8]), pytest.approx([0.6, 0.8])]
    assert loads == ["custom/bge-tiny"] and ad.dimensions == 2
    assert ad.fingerprint == embedding_fingerprint(model_id="custom/bge-tiny", dimensions=2)
    ok, msg = await ad.health_check()
    assert ok is True and "custom/bge-tiny" in msg and "dims=2" in msg


async def test_fastembed_adapter_arch06_nonblocking_aclose_and_concurrency() -> None:
    entered, release, loads = threading.Event(), threading.Event(), []

    def _slow_embed(docs: Sequence[str]) -> list[list[float]]:
        entered.set()
        assert release.wait(timeout=2.0)
        return [[3.0, 4.0] for _ in docs]

    slow = NS(embed=_slow_embed)
    ad = FE(model_factory=lambda name: (loads.append(name), slow)[1])
    embed_task = asyncio.create_task(ad.embed(["hold-lock"]))
    while not entered.is_set():
        await asyncio.sleep(0.005)
    close_task = asyncio.create_task(ad.aclose())
    ticks: list[float] = []
    for _ in range(5):
        t0 = time.monotonic()
        await asyncio.sleep(0.015)
        ticks.append(time.monotonic() - t0)
    assert not close_task.done() and max(ticks) < 0.15
    release.set()
    vecs, _ = await asyncio.gather(embed_task, close_task)
    assert vecs == [pytest.approx([0.6, 0.8])] and len(loads) == 1
    await ad.aclose()
    for call_args in (["after-close"], []):
        await _araises(RuntimeError, ad.embed(call_args))
    assert await ad.health_check() == (False, "adapter closed") and len(loads) == 1
