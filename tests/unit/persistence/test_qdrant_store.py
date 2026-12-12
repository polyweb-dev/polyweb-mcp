"""Unit tests for QdrantVectorCacheStore: REST v1.13 protocol, TLA-06 CAS, SSRF, and parsing."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from polyweb.models.cache import CacheBackendKind, SemanticPointer
from polyweb.persistence.cache import QdrantVectorCacheStore, SemanticCacheStore
from polyweb.persistence.cache.qdrant_store import qdrant_point_id
from polyweb.persistence.cache.sqlite_vec_store import _MAX_SCOPE_FILTERS, MAX_VECTOR_DIMENSIONS

NOW, URL, COL = 1_765_000_000, "http://qdrant.local:6333", "polyweb_semantic_cache"
R = httpx.Response
INDEXES = {"scope", "context_hash", "embedding_fingerprint", "exact_key"}
INDEXES |= {"category", "expires_at", "pinned", "entry_version"}


def _ptr(eid: str = "e1", **upd: Any) -> SemanticPointer:
    d: dict[str, Any] = {"entry_id": eid, "exact_key": f"k-{eid}", "scope": "project:a1:p1"}
    d |= {"context_hash": "ctx-1", "embedding_fingerprint": "fp-1", "normalized_query": f"n {eid}"}
    d |= {"raw_query": f"r {eid}", "created_at_epoch": NOW - 60, "expires_at_epoch": NOW + 300}
    return SemanticPointer(**(d | upd))


def _q(scopes: Any = ("project:a1:p1",), **upd: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"scopes": scopes, "context_hash": "ctx-1", "embedding_fingerprint": "fp-1"}
    return d | {"dense_vector": [1.0, 0.0], "now_epoch": NOW} | upd


def _info(dims: Any, pts: int = 0) -> dict[str, Any]:
    cfg = {"params": {"vectors": {"dense": {"size": dims}}}}
    return {"result": {"config": cfg, "points_count": pts}}


def _store(
    fn: Callable[[httpx.Request], Any], key: str | None = "  secret-99  ", redir: bool = False
) -> tuple[httpx.AsyncClient, QdrantVectorCacheStore]:
    c = httpx.AsyncClient(transport=httpx.MockTransport(fn), follow_redirects=redir)
    return c, QdrantVectorCacheStore(f"{URL}/", api_key=key, client=c)


async def test_round_trip_init_upsert_query_tla06_and_chunked_delete() -> None:
    cols: dict[str, int] = {}
    indexes, pts, queries, chunks = {}, {}, [], []

    def handler(req: httpx.Request) -> R:
        p, m, b = req.url.path, req.method, (json.loads(req.content) if req.content else {})
        assert req.headers.get("api-key") == "secret-99"
        assert (req.headers.get("content-type") == "application/json") == (m != "GET")
        if m == "GET":
            if p == "/readyz":
                return R(200)
            return R(200, json=_info(cols[COL], len(pts))) if COL in cols else R(404)
        if m == "PUT" and p == f"/collections/{COL}":
            assert b["vectors"]["dense"]["distance"] == "Cosine"
            assert b["quantization_config"]["scalar"]["always_ram"] is True
            cols[COL] = b["vectors"]["dense"]["size"]
            return R(200, json={"result": True})
        assert req.url.params.get("wait") == "true" or p.endswith("/points/query")
        if p.endswith("/index"):
            indexes[b["field_name"]] = b["field_schema"]
            return R(202 if b["field_name"] == "pinned" else 200, json={"result": True})
        if p.endswith("/points"):
            pts.update({pt["id"]: pt for pt in b["points"]})
        elif p.endswith("/points/query"):
            queries.append(b)
            rows = [{"id": k, "score": 0.95, "payload": v["payload"]} for k, v in pts.items()]
            return R(200, json={"result": {"points": rows}})
        else:
            must = b["filter"]["must"]
            if len(must) == 1:
                chunks.append(must[0]["match"]["any"])
                for pid in [k for k, v in pts.items() if v["payload"]["exact_key"] in chunks[-1]]:
                    pts.pop(pid, None)
            elif (pt := pts.get(must[0]["has_id"][0])) and pt["payload"]["entry_version"] == must[
                1
            ]["match"]["value"]:
                pts.pop(must[0]["has_id"][0])
        return R(200, json={"result": {"status": "completed"}})

    client, store = _store(handler)
    async with client:
        assert isinstance(store, SemanticCacheStore) and store.dimensions is None
        assert store.backend_kind is CacheBackendKind.QDRANT and store.base_url == URL
        assert store.collection == COL and "secret-99" not in repr(store)
        assert qdrant_point_id("e1") == str(uuid.uuid5(uuid.NAMESPACE_URL, "polyweb:cache:e1"))
        assert await store.upsert_pointer(_ptr("e-b"), dense_vector=[3.0, 4.0])
        assert await store.upsert_pointer(_ptr("e-a", entry_version=2), dense_vector=[0.6, 0.8])
        assert store.dimensions == 2 and set(indexes) == INDEXES
        assert indexes["scope"] == {"type": "keyword", "is_tenant": True}
        aid = qdrant_point_id("e-a")
        assert pts[aid]["vector"]["dense"] == pytest.approx([0.6, 0.8], abs=1e-6)
        assert len(pts[aid]["payload"]) == 12 and "payload_json" not in pts[aid]["payload"]
        assert await store.query_similar(**_q(scopes=())) == []
        sc = ("project:a1:p1", "", "account:a1", "project:a1:p1")
        hits = await store.query_similar(**_q(sc, limit=1, min_score=0.9))
        assert [m.entry_id for m in hits] == ["e-a"]
        flt = queries[0]["filter"]
        assert flt["must"][0]["match"]["any"] == ["project:a1:p1", "account:a1"]
        assert flt["must"][3]["should"][0] == {"key": "pinned", "match": {"value": True}}
        assert flt["must"][3]["should"][1] == {"key": "expires_at", "range": {"gt": NOW}}
        assert flt["must_not"][0]["match"]["value"] == "realtime"
        div = store.delete_if_version
        assert await div(entry_id="e-a", expected_entry_version=1) and aid in pts
        assert await div(entry_id="e-a", expected_entry_version=2) and aid not in pts
        keys = ["", "k-0", "k-0", *(f"k-{i}" for i in range(420))]
        assert await store.delete_by_keys(keys) == 420 and [len(c) for c in chunks] == [400, 20]
        expected_hc = (True, f"Qdrant ready (collection={COL}, dims=2, points=1)")
        assert await store.health_check() == expected_hc


async def test_ensure_ready_concurrency_409_conflict_and_errors() -> None:
    calls = {"get": 0, "put": 0, "m": 0}

    async def race(req: httpx.Request) -> R:
        if req.method == "GET":
            calls["get"] += 1
            if calls["get"] == 1:
                await asyncio.sleep(0)
            return R(404) if calls["get"] == 1 else R(200, json=_info(4))
        calls["put"] += int("/index" not in req.url.path)
        return R(409)

    c1, s1 = _store(race)
    async with c1:
        await asyncio.gather(s1.ensure_ready(dimensions=4), s1.ensure_ready(dimensions=4))
        assert s1.dimensions == 4 and calls["get"] == 2 and calls["put"] == 1

    def m409(r: httpx.Request) -> R:
        calls["m"] += int(r.method == "GET")
        return R(409 if r.method == "PUT" else (404 if calls["m"] == 1 else 200), json=_info(8))

    unnamed = {"result": {"config": {"params": {"vectors": {"size": 4}}}}}
    he = httpx.HTTPStatusError
    for fn, exc in (
        (lambda _r: R(200, json=_info(8)), ValueError),
        (lambda _r: R(200, json=_info(True)), ValueError),
        (lambda _r: R(200, json=unnamed), ValueError),
        (lambda _r: R(200, text="bad"), ValueError),
        (lambda _r: R(401), he),
        (lambda r: R(404 if r.method == "GET" else 500), he),
        (lambda r: R(404 if r.method == "GET" else 500 if "/index" in r.url.path else 201), he),
        (m409, ValueError),
    ):
        client, store = _store(fn)
        async with client:
            with pytest.raises(exc):
                await store.ensure_ready(dimensions=4)
            assert store.dimensions is None


async def test_query_similar_malformed(caplog: pytest.LogCaptureFixture) -> None:
    g = {"entry_id": "e", "exact_key": "k", "scope": "s", "normalized_query": "q"}
    g |= {"raw_query": "Q", "category": "evergreen"}
    js = json.dumps(g)
    rows: list[tuple[Any, Any]] = [(True, {}), ("0.9", {}), (2.5, {}), (0.9, None)]
    rows += [(0.9, {"entry_id": " "}), (0.9, {"raw_query": 123}), (0.9, {"category": 99})]
    rows += [(0.9, {"category": "bogus"}), (0.9, {"category": "realtime"})]
    rows += [(1.0000004, {"entry_id": "e-b"}), (1.0000002, {"entry_id": "e-a"})]
    rows += [(-1.0000004, {"entry_id": "e-neg"}), (0.4, {"entry_id": "e-low"})]
    items = ['"bad"', f'{{"score":1{"0" * 400},"payload":{js}}}', f'{{"score":NaN,"payload":{js}}}']
    items += [json.dumps({"score": s, "payload": None if u is None else g | u}) for s, u in rows]
    body = '{"result":{"points":[' + ",".join(items) + "]}}"
    q_resps = [R(200, text="bad"), R(200, json=["bad"]), R(200, json={"result": {"points": "x"}})]
    q_resps += [R(200, text=body), R(200, text=body)]
    client, store = _store(lambda r: R(200, json=_info(2)) if r.method == "GET" else q_resps.pop(0))
    caplog.set_level(logging.WARNING, logger="polyweb.persistence.cache.qdrant_store")
    async with client:
        for _ in range(3):
            assert await store.query_similar(**_q()) == []
        top = await store.query_similar(**_q(limit=2, min_score=0.5))
        assert [(m.entry_id, m.score) for m in top] == [("e-a", 1.0), ("e-b", 1.0)]
        all_m = await store.query_similar(**_q(limit=5, min_score=-1.0))
        assert [m.entry_id for m in all_m] == ["e-a", "e-b", "e-low", "e-neg"]
        assert all_m[-1].score == -1.0 and "malformed" in caplog.text


async def test_delete_404_http_errors_and_redirect_rejection() -> None:
    calls = {"del": 0, "imds": 0}
    redir = R(302, headers={"Location": "http://169.254.169.254/latest"})

    def handler(req: httpx.Request) -> R:
        assert req.url.host != "169.254.169.254"
        if not req.url.path.endswith("/points/delete"):
            return redir
        calls["del"] += 1
        if calls["del"] == 2:
            return R(200, json={"result": True})
        return R(404) if calls["del"] in (1, 3, 4) else redir

    client, store = _store(handler, key="   ", redir=True)
    async with client:
        assert await store.delete_by_keys([]) == 0 == await store.delete_by_keys(["", ""])
        assert await store.delete_by_keys(["k-1"]) == 0
        assert await store.delete_by_keys([f"k-{i}" for i in range(410)]) == 400
        assert await store.delete_if_version(entry_id="e1", expected_entry_version=1) is False
        for coro in (store.delete_by_keys(["k-1"]), store.ensure_ready(dimensions=2)):
            with pytest.raises(httpx.HTTPStatusError):
                await coro


async def test_client_ownership_aclose_and_health_check() -> None:
    owned = QdrantVectorCacheStore(URL, api_key="top-secret")
    assert owned._client.follow_redirects is False
    await owned.aclose()
    await owned.aclose()
    assert await owned.health_check() == (False, "Qdrant store is closed")
    closed = [owned.ensure_ready(dimensions=2), owned.upsert_pointer(_ptr(), dense_vector=[1, 0])]
    closed += [owned.query_similar(**_q()), owned.delete_by_keys(["k1"])]
    closed += [owned.delete_if_version(entry_id="e1", expected_entry_version=1)]
    for coro in closed:
        with pytest.raises(RuntimeError, match="closed"):
            await coro

    def _hc(req: httpx.Request, code: int, resp: R | Exception) -> R:
        if req.url.path == "/readyz":
            return R(code)
        if isinstance(resp, Exception):
            raise resp
        return resp

    for code, resp, ok_exp, snip in (
        (503, R(200), False, "HTTP 503"),
        (200, R(404), True, "not created yet"),
        (200, R(401), False, "HTTP 401"),
        (200, R(200, json={"result": {"points_count": True}}), True, "points=0"),
        (200, R(200, text="bad-json"), True, "dims=None, points=0"),
        (200, httpx.ConnectError("failed with top-secret"), False, "ConnectError"),
    ):
        client, store = _store(lambda req, c=code, r=resp: _hc(req, c, r), key="top-secret")
        async with client:
            ok, msg = await store.health_check()
            assert ok is ok_exp and snip in msg and "top-secret" not in msg
            await store.aclose()
            assert not client.is_closed
    assert await store.health_check() == (False, "Qdrant store is closed")
    with pytest.raises(RuntimeError, match="closed"):
        await store.ensure_ready(dimensions=2)


async def test_constructor_and_method_boundary_validation() -> None:
    bad_t = [("base_url", 123), ("allow_private", "no"), ("collection", 123), ("api_key", 1)]
    for k, v in (*bad_t, ("timeout_seconds", True), ("client", "x")):
        with pytest.raises(TypeError):
            QdrantVectorCacheStore(**({"base_url": URL} | {k: v}))
    urls = ("  ", "http://169.254.169.254", "http://u:p@127.0.0.1:6333", "ftp://qdrant.local:6333")
    bad_v: list[dict[str, Any]] = [{"base_url": u} for u in (*urls, "http://127.0.0.1:6333?q=1")]
    bad_v += [{"base_url": "http://127.0.0.1:6333", "allow_private": False}]
    bad_v += [{"collection": c} for c in ("../a", "a..b", "a/b", "a?b", "a#b", "a b", "a" * 129)]
    bad_v += [{"api_key": k} for k in ("k\r\nX: 1", "k\x00", "k\x7f")]
    for kw in (*bad_v, *({"timeout_seconds": t} for t in (0, -1.0, float("nan"), float("inf")))):
        with pytest.raises(ValueError):
            QdrantVectorCacheStore(**({"base_url": URL} | kw))

    seen: list[int] = []
    client, store = _store(lambda _r: seen.append(1) or R(200, json=_info(2)), key=None)
    async with client:
        await store.ensure_ready(dimensions=2)
        seen.clear()
        bad: Any = 123
        up, div, qs = store.upsert_pointer, store.delete_if_version, store.query_similar
        p0 = _ptr().model_copy(update={"entry_version": 0})
        many = [f"s{i}" for i in range(_MAX_SCOPE_FILTERS + 1)]
        checks: tuple[tuple[Callable[[], Any], type[Exception]], ...] = (
            (lambda: qdrant_point_id(" "), ValueError),
            (lambda: store.ensure_ready(dimensions=True), TypeError),
            (lambda: store.ensure_ready(dimensions=MAX_VECTOR_DIMENSIONS + 1), ValueError),
            (lambda: up(bad, dense_vector=[1, 0]), TypeError),
            (lambda: up(_ptr(), dense_vector=[1, 0, 0]), ValueError),
            (lambda: up(_ptr(), dense_vector=[True, 0]), TypeError),
            (lambda: up(_ptr(), dense_vector=memoryview(b"ab")), TypeError),
            (lambda: up(p0, dense_vector=[1, 0]), ValueError),
            (lambda: qs(**_q(memoryview(b""))), TypeError),
            (lambda: qs(**_q(many)), ValueError),
            (lambda: qs(**_q(min_score=float("nan"))), ValueError),
            (lambda: store.delete_by_keys(memoryview(b"k")), TypeError),
            (lambda: div(entry_id="e1", expected_entry_version=0), ValueError),
            (lambda: div(entry_id="e1", expected_entry_version=True), TypeError),
        )
        for fn, exc in checks:
            with pytest.raises(exc):
                res = fn()
                if hasattr(res, "__await__"):
                    await res
        assert not seen
