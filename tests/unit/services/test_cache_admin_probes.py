"""Unit tests for cache_admin_probes connection probes and interactive classification."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import cast
from uuid import uuid4

import httpx
from pydantic import SecretStr
from pytest import MonkeyPatch, mark, raises
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters import cache_embedding as ce
from polyweb.models import cache, cache_admin, projects, settings, users
from polyweb.persistence import sqlite_fast, storage
from polyweb.persistence.cache import protocols, sqlite_schema
from polyweb.services import authorization, cache_admin_probes, cache_volatility

cm, ca, pm, sm, probes = cache, cache_admin, projects, settings, cache_admin_probes
_CFG, _DOC, _VS = sm.SystemCacheDefaults, sm.SystemSettingsDocument, protocols.SemanticCacheStore
_TGT, _EB, _RB = ca.CacheTestTarget, cm.EmbeddingBackendKind, cm.RerankBackendKind
_CB, _VB, _S, _U = cm.ClassifierBackendKind, cm.CacheBackendKind, SecretStr, users.UserPrincipal
_MOD, _PRIV, _AUTH = "polyweb.services.cache_admin_probes", "http://127.0.0.1:8080", "authorization"
_UID, _AD, _R = uuid4(), authorization.AuthorizationDenied, storage.SQLiteRepository
_ADMIN = _U(id=_UID, email="a@x.io", session_id=_UID, is_active=True, is_verified=True)
_RO, _NONE = (_ADMIN.model_copy(update={"id": uuid4(), "email": e}) for e in ("r@x.io", "n@x.io"))
_FULL_CFG = _CFG(
    backend=_VB.QDRANT,
    qdrant_url="https://q.io:6333",
    embedding_backend=_EB.OPENAI_COMPAT,
    embedding_base_url="https://emb.io/v1",
    rerank_backend=_RB.TEI,
    rerank_base_url="https://rr.io",
    classifier_backend=_CB.SYSTEMONE_HTTP,
)
_COL = {"result": {"points_count": 3, "config": {"params": {"vectors": {"dense": {"size": 512}}}}}}
_COH = {"results": [{"index": 0, "relevance_score": 0.9}, {"index": 1, "relevance_score": 0.1}]}
_HTTP_MAP: dict[str, object] = {
    "/v1/embeddings": {"data": [{"index": 0, "embedding": [1.0] + [0.0] * 511}]},
    "/rerank": [{"index": 0, "score": 0.9}, {"index": 1, "score": 0.1}],
    "/v1/rerank": _COH,
    "/v2/rerank": _COH,
    "/readyz": "ok",
    "/collections/c2": _COL,
}
_PW, _SS, _JM = pm.PermissionAction.SYSTEM_SETTINGS_WRITE, pm.ScopeType.SYSTEM, "typesafe/jev-1.14"
_DENIED = _AD(pm.AuthorizationDecision(allowed=False, required_permission=_PW, scope_type=_SS))


class _Stub:
    def __init__(self, ok: bool = True, detail: str = "ok", **kw: object) -> None:
        g = kw.get
        self.ok, self.detail, self.closed = ok, detail, 0
        self.dimensions, self.boom = cast(int | None, g("dims")), cast(Exception | None, g("boom"))
        self.backend_kind = cast(_VB, g("kind", _VB.SQLITE))
        self.res = cast(cm.ClassificationResult | None, g("res"))

    async def health_check(self) -> tuple[bool, str]:
        if self.boom is not None:
            raise self.boom
        return self.ok, self.detail

    async def classify(self, _q: str, **_kw: object) -> cm.ClassificationResult:
        return cast(cm.ClassificationResult, self.res)

    async def aclose(self) -> None:
        self.closed += 1


class _Harness:
    def __init__(self, doc: _DOC, slots: dict[str, str] | None = None) -> None:
        self.doc, self.slots, self.repo = doc, dict(slots or {}), cast(_R, self)
        self.reads = self.vreads = self.vwrites = 0
        self.has_vault, self.actor, self.priv, self.jev = True, _ADMIN, True, "ok"
        self.calls, self.cli = list[httpx.Request](), cast(httpx.AsyncClient | None, None)
        self.vstore, self.db_path = cast(_VS | None, None), cast(Path | str | None, None)

    async def get(self, name: str) -> str | None:
        self.vreads += 1
        return self.slots.get(name)

    async def _write(self, *_args: object) -> None:
        self.vwrites += 1

    set = delete = _write

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, object())

    def http(self) -> httpx.AsyncClient:
        def _h(req: httpx.Request) -> httpx.Response:
            self.calls.append(req)
            if (b := _HTTP_MAP.get(req.url.path)) is not None:
                return httpx.Response(200, json=b)
            if self.jev == "timeout":
                raise httpx.ReadTimeout("slow", request=req)
            if self.jev in ("503", "badjson"):
                return httpx.Response(503 if self.jev == "503" else 200, text="{bad")
            ok = self.jev != "sens"
            vc, sc = ("dynamic", "tech_news_pricing") if ok else ("evergreen", "sensitive_or_pii")
            ans = {
                "volatility": {"type": "choice", "choice": vc, "confidence": 0.91},
                "cacheable": {"type": "noul", "noul": 0.9 if ok else 0.1},
                "sub_category": {"type": "choice", "choice": sc, "confidence": 0.95},
            }
            mdl = "sk+jev/1" if self.jev == "leak" else _JM
            return httpx.Response(200, json={"model": mdl, "answers": ans})

        self.cli = httpx.AsyncClient(transport=httpx.MockTransport(_h))
        return self.cli

    async def get_system_settings(self, actor: users.UserPrincipal) -> _DOC:
        self.reads += 1
        if actor.id == _NONE.id:
            raise _DENIED
        return self.doc

    async def _perm(self, *args: object, **_kw: object) -> None:
        if cast(users.UserPrincipal, args[2]).id != _ADMIN.id:
            raise _DENIED

    def install(self, mp: MonkeyPatch) -> _Harness:
        mp.setattr("polyweb.services.cache_admin.SettingsService", lambda _r: self)
        mp.setattr(f"{_MOD}.SettingsService", lambda _r: self)
        mp.setattr("polyweb.services.cache_admin.require_system_permission", self._perm)
        return self

    async def c(self, target: ca.CacheTestTarget, **kw: object) -> ca.CacheConnectionTestResponse:
        req = ca.CacheConnectionTestRequest.model_validate({"target": target, **kw})
        return await probes.test_connection(
            self.repo,
            self if self.has_vault else None,
            self.actor,
            req,
            allow_private_endpoints=self.priv,
            vector_store=self.vstore,
            cache_db_path=self.db_path,
            http_client=self.cli,
        )

    async def q(self, q: str, op: str = "search", bkd: object = None) -> ca.CacheClassifyResponse:
        req = ca.CacheClassifyRequest.model_validate({"query": q, "operation": op, "backend": bkd})
        v = self if self.has_vault else None
        return await probes.classify_query(
            self.repo, v, self.actor, req, allow_private_endpoints=self.priv, http_client=self.cli
        )


@mark.asyncio
async def test_build_embedding_adapter() -> None:
    b = probes.build_embedding_adapter
    assert not (b(backend=_EB.NONE) or b(backend=_EB.TEI) or b(backend=_EB.TEI, base_url=" "))
    f1, f2 = b(backend=_EB.FASTEMBED), b(backend=_EB.FASTEMBED, model="m", dimensions=256)
    assert isinstance(f1, ce.FastEmbedAdapter) and f1.model == ce.DEFAULT_FASTEMBED_MODEL
    assert isinstance(f2, ce.FastEmbedAdapter) and (f2.model, f2.dimensions) == ("m", 256)
    async with httpx.AsyncClient() as cli:
        oa = b(backend=_EB.OPENAI_COMPAT, base_url="https://e.io/v1", model="m1", client=cli)
        assert isinstance(oa, ce.OpenAICompatibleEmbeddingAdapter)
    with raises(ValueError, match="private"):
        b(backend=_EB.TEI, base_url=_PRIV, allow_private_endpoints=False)
    for bkd, priv in ((_EB.NONE, cast(bool, 1)), (cast(cm.EmbeddingBackendKind, "bad"), True)):
        with raises(TypeError):
            b(backend=bkd, allow_private_endpoints=priv)


@mark.asyncio
async def test_connection_authz_ssrf_and_probes(monkeypatch: MonkeyPatch, tmp_path: Path) -> None:
    keys = {f"cache.{s}.r0": f"sk-{s}" for s in ("embedding", "rerank", "qdrant", "classifier")}
    h = _Harness(_DOC(cache=_FULL_CFG), keys).install(monkeypatch)
    h.actor, h.priv = _RO, False
    async with h.http():
        ssrf_k = ("embedding_base_url", "rerank_base_url", "qdrant_url", "classifier_base_url")
        for tgt, key in zip(_TGT, ssrf_k, strict=True):
            with raises(_AD):
                await h.c(tgt, **{key: _PRIV})
        assert (h.reads, h.vreads, len(h.calls)) == (0, 0, 0)
        h.actor, h.priv = _ADMIN, cast(bool, 1)
        with raises(TypeError, match="allow_private_endpoints"):
            await h.c(_TGT.CLASSIFIER)
        h.priv = False
        assert "private" in (await h.c(_TGT.EMBEDDING, embedding_base_url=_PRIV)).detail
        assert h.vreads == 0 and not h.calls
        h.priv = True
        tb, lq = " \nTraceback (most recent call last):\n sk-qdrant", _Stub(kind=_VB.QDRANT)
        m, bad, ro, tp = tmp_path / "m.db", tmp_path / "b.db", tmp_path / "c.db", str(tmp_path)
        bad.write_bytes(b"bad")
        sqlite_schema.ensure_cache_database(ro)
        off, orig, aio = list[object](), asyncio.to_thread, probes.asyncio
        monkeypatch.setattr(aio, "to_thread", lambda f, *a: (off.append(f), orig(f, *a))[1])
        ro.chmod(0o444)
        try:
            for vs, p, ok_e, sub in (
                (_Stub(detail="   "), None, True, "Connection probe succeeded"),
                (_Stub(ok=False, detail=tb), None, False, "Connection probe failed"),
                (lq, None, True, "Embedded SQLite"),
                (lq, ":memory:", False, "invalid"),
                (lq, m, True, "not initialized"),
                (lq, tmp_path, False, "must be a file"),
                (lq, bad, False, "unavailable"),
                (lq, ro, True, "0 pointers"),
            ):
                h.vstore, h.db_path = cast(_VS, vs), p
                r = await h.c(_TGT.VECTOR_STORE, backend=_VB.SQLITE)
                assert r.ok is ok_e and sub in r.detail and tp not in r.detail and not vs.closed
            w = ro.with_name("c.db-wal")
            assert not m.exists() and len(off) == 4 and (not w.exists() or not w.stat().st_size)
        finally:
            ro.chmod(0o644)
        with closing(sqlite_fast.SQLiteFastExecutor(ro)) as ex:
            r = await h.c(_TGT.VECTOR_STORE, backend=_VB.SQLITE)
            assert r.ok and "0 pointers" in r.detail and not ex.is_closed and len(off) == 4
        h.vstore = h.db_path = None
        rr_in = {"rerank_base_url": "https://alt.io", "rerank_api_key": _S("sk-in")}
        q_x = {"qdrant_url": "https://other-q.io:6333", "qdrant_collection": "c2"}
        for tgt, kw, hdr, val in (
            (_TGT.EMBEDDING, {}, _AUTH, "Bearer sk-embedding"),
            (_TGT.EMBEDDING, {"embedding_base_url": "https://other.io/v1"}, _AUTH, None),
            (_TGT.RERANK, {"rerank_backend": _RB.COHERE_V2}, _AUTH, "Bearer sk-rerank"),
            (_TGT.RERANK, {"rerank_backend": _RB.OPENAI_COMPAT}, _AUTH, "Bearer sk-rerank"),
            (_TGT.RERANK, rr_in, _AUTH, "Bearer sk-in"),
            (_TGT.VECTOR_STORE, {"qdrant_collection": "c2"}, "api-key", "sk-qdrant"),
            (_TGT.VECTOR_STORE, q_x, "api-key", None),
            (_TGT.CLASSIFIER, {}, _AUTH, "Bearer sk-classifier"),
            (_TGT.CLASSIFIER, {"classifier_base_url": "https://evil.io"}, _AUTH, None),
        ):
            r = await h.c(tgt, **kw)
            assert r.ok and h.calls[-1].headers.get(hdr) == val
            if tgt is _TGT.EMBEDDING and not kw:
                assert (r.detected_dimensions, r.dimension_mismatch) == (512, False)
                assert json.loads(h.calls[-1].content)["dimensions"] == 512
        # Non-MRL server returning 512d when configured for 256d reports accurate mismatch.
        rm = await h.c(_TGT.EMBEDDING, embedding_dimensions=256)
        assert rm.ok and (
            rm.detected_dimensions,
            rm.configured_dimensions,
            rm.dimension_mismatch,
        ) == (
            512,
            256,
            True,
        )
        assert json.loads(h.calls[-1].content)["dimensions"] == 256
        h.has_vault = False
        rk = await h.c(_TGT.CLASSIFIER, classifier_base_url="http://127.0.0.1:8080/decisions")
        assert rk.ok and h.calls[-1].headers.get(_AUTH) is None
        h.has_vault = True
        h.slots["cache.embedding.r0"] = "bad key"
        for tgt, kw, ok_e, sub in (
            (_TGT.EMBEDDING, {}, False, "whitespace"),
            (_TGT.EMBEDDING, {"embedding_backend": _EB.NONE}, False, "none"),
            (_TGT.RERANK, {"rerank_backend": _RB.NONE}, False, "none"),
            (_TGT.CLASSIFIER, {"classifier_backend": _CB.HEURISTIC}, True, "heuristic"),
            (_TGT.CLASSIFIER, {"classifier_backend": _CB.SYSTEMONE_MOCK}, False, "systemone_mock"),
        ):
            assert (r := await h.c(tgt, **kw)).ok is ok_e and sub in r.detail
    h.doc = _DOC(cache=_CFG(backend=_VB.QDRANT, embedding_backend=_EB.TEI, rerank_backend=_RB.TEI))
    for tgt in (_TGT.EMBEDDING, _TGT.RERANK, _TGT.VECTOR_STORE):
        assert not (await h.c(tgt)).ok
    fkw = {"embedding_backend": _EB.FASTEMBED, "embedding_api_key": _S("sk-in")}
    for ok, d, m, boom, sub in (
        (True, 384, True, None, "ok"),
        (False, None, False, None, "ok"),
        (False, None, False, RuntimeError("x sk-in"), "RuntimeError"),
    ):
        st = _Stub(ok=ok, dims=d, boom=boom)
        monkeypatch.setattr(f"{_MOD}.build_embedding_adapter", lambda _s=st, **_k: _s)
        r = await h.c(_TGT.EMBEDDING, **fkw)
        assert (r.ok, r.detected_dimensions, r.dimension_mismatch, st.closed) == (ok, d, m, 1)
        assert sub in r.detail and "sk-in" not in r.detail
    assert lq.closed == 0 and h.vwrites == 0


@mark.asyncio
async def test_classify_query_authz_jev_and_fallbacks(monkeypatch: MonkeyPatch) -> None:
    h = _Harness(_DOC(cache=_FULL_CFG), {"cache.classifier.r0": "sk+jev/1"}).install(monkeypatch)
    for a, p, exc in ((_NONE, True, _AD), (_ADMIN, cast(bool, 1), TypeError), (_RO, True, _AD)):
        h.actor, h.priv = a, p
        with raises(exc):
            await h.q("what is tcp")
    for act, priv, has_v, url, q, op, bkd, sub in (
        (_RO, True, True, None, "what is quicksort", "search", _CB.HEURISTIC, ""),
        (_RO, True, True, None, "https://wikipedia.org/wiki/TCP", "fetch", _CB.HEURISTIC, ""),
        (_RO, True, True, None, "what is tcp", "search", _CB.SYSTEMONE_MOCK, "systemone_mock"),
        (_ADMIN, False, True, _PRIV, "what is tcp", "search", None, "private"),
    ):
        h.actor, h.priv, h.has_vault = act, priv, has_v
        h.doc = _DOC(cache=_FULL_CFG.model_copy(update={"classifier_base_url": url}))
        assert (r := await h.q(q, op, bkd)).source is _CB.HEURISTIC and sub in r.reason
    assert h.vreads == 0
    h.doc = _DOC(cache=_FULL_CFG)
    h.actor, h.priv = _ADMIN, True
    async with h.http():
        h.has_vault = False
        r_keyless = await h.q("latest release", "fetch")
        assert r_keyless.source is _CB.SYSTEMONE_HTTP and h.calls[-1].headers.get(_AUTH) is None
        h.has_vault = True
        for m, q, op, src, t, note in (
            ("ok", "latest release", "fetch", _CB.SYSTEMONE_HTTP, 180, ""),
            ("leak", "latest release", "fetch", _CB.SYSTEMONE_HTTP, 180, ""),
            ("sens", "my ssn", "search", _CB.SYSTEMONE_HTTP, 0, ""),
            ("503", "what is tcp", "search", _CB.HEURISTIC, -1, "HTTPStatusError"),
            ("timeout", "what is tcp", "search", _CB.HEURISTIC, -1, "ReadTimeout"),
            ("badjson", "what is tcp", "search", _CB.HEURISTIC, -1, "JSONDecodeError"),
        ):
            h.jev = m
            r = await h.q(q, op)
            assert r.source is src and note in r.reason and (t < 0 or r.inference_ms is not None)
            assert t < 0 or (r.recommended_ttl_seconds, r.cacheable, r.model) == (t, t > 0, _JM)
    base = cache_volatility.classify_query_heuristic("latest", policy=cm.EffectiveCachePolicy())
    rsn = "ok sk+jev/1 sk%2Bjev%2F1 https://i.io/x"
    upd = {"recommended_ttl_seconds": 999_999, "source": _CB.SYSTEMONE_HTTP, "reason": rsn}
    stub, h.cli = _Stub(res=base.model_copy(update=upd)), None
    monkeypatch.setattr(f"{_MOD}.cc.build_query_classifier", lambda **_k: stub)
    rc = await h.q("release")
    assert (rc.recommended_ttl_seconds, rc.inference_ms, rc.model) == (180, None, None)
    assert stub.closed == 1 and "[URL]" in rc.reason
    assert not any(s in rc.reason for s in ("sk+jev/1", "sk%2Bjev%2F1"))
