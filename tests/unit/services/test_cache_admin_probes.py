"""Unit tests for cache_admin_probes connection probes and interactive classification."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import cast
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from polyweb.adapters import cache_embedding as ce
from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models import projects as pm
from polyweb.models import settings as sm
from polyweb.models.users import UserPrincipal
from polyweb.persistence.cache.protocols import SemanticCacheStore
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import cache_admin_probes as probes
from polyweb.services.authorization import AuthorizationDenied
from polyweb.services.cache_volatility import classify_query_heuristic

_CFG, _DOC, _VS = sm.SystemCacheDefaults, sm.SystemSettingsDocument, SemanticCacheStore
_TGT, _EB, _RB = ca.CacheTestTarget, cm.EmbeddingBackendKind, cm.RerankBackendKind
_CB, _VB, _S = cm.ClassifierBackendKind, cm.CacheBackendKind, SecretStr
_MOD, _PRIV, _AUTH = "polyweb.services.cache_admin_probes", "http://127.0.0.1:8080", "authorization"
_UID = uuid4()
_ADMIN = UserPrincipal(id=_UID, email="a@x.io", session_id=_UID, is_active=True, is_verified=True)
_RO = _ADMIN.model_copy(update={"id": uuid4(), "email": "r@x.io"})
_NONE = _ADMIN.model_copy(update={"id": uuid4(), "email": "n@x.io"})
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
_HTTP_MAP: dict[str, object] = {
    "/v1/embeddings": {"data": [{"index": 0, "embedding": [1.0] + [0.0] * 511}]},
    "/rerank": [{"index": 0, "score": 0.9}, {"index": 1, "score": 0.1}],
    "/readyz": "ok",
    "/collections/c2": _COL,
}
_PW, _SS, _AD = pm.PermissionAction.SYSTEM_SETTINGS_WRITE, pm.ScopeType.SYSTEM, AuthorizationDenied
_DENIED = AuthorizationDenied(
    pm.AuthorizationDecision(allowed=False, required_permission=_PW, scope_type=_SS)
)


class _Stub:
    def __init__(self, ok: bool = True, detail: str = "ok", **kw: object) -> None:
        self.ok, self.detail, self.closed = ok, detail, 0
        self.dimensions = cast(int | None, kw.get("dims"))
        self.backend_kind = cast(cm.CacheBackendKind, kw.get("kind", _VB.SQLITE))
        self.boom = cast(Exception | None, kw.get("boom"))
        self.res = cast(cm.ClassificationResult | None, kw.get("res"))

    async def health_check(self) -> tuple[bool, str]:
        if self.boom is not None:
            raise self.boom
        return self.ok, self.detail

    async def classify(self, _q: str, **_kw: object) -> cm.ClassificationResult:
        assert self.res is not None
        return self.res

    async def aclose(self) -> None:
        self.closed += 1


class _Harness:
    def __init__(self, doc: _DOC, slots: dict[str, str] | None = None) -> None:
        self.doc, self.slots, self.repo = doc, dict(slots or {}), cast(SQLiteRepository, self)
        self.reads = self.vreads = self.vwrites = 0
        self.has_vault, self.actor, self.priv, self.jev = True, _ADMIN, True, "ok"
        self.calls, self.cli = list[httpx.Request](), cast(httpx.AsyncClient | None, None)
        self.vstore, self.db_path = cast(_VS | None, None), cast(str | None, None)

    async def get(self, name: str) -> str | None:
        self.vreads += 1
        return self.slots.get(name)

    async def set(self, name: str, value: str) -> None:
        self.vwrites += 1

    async def delete(self, name: str) -> None:
        self.vwrites += 1

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        yield cast(AsyncSession, object())

    def http(self) -> httpx.AsyncClient:
        def _h(req: httpx.Request) -> httpx.Response:
            self.calls.append(req)
            if (b := _HTTP_MAP.get(req.url.path)) is not None:
                return httpx.Response(200, json=b)
            if self.jev == "503":
                return httpx.Response(503, text="down")
            ok = self.jev != "sens"
            vc, sc = ("dynamic", "tech_news_pricing") if ok else ("evergreen", "sensitive_or_pii")
            ans = {
                "volatility": {"type": "choice", "choice": vc, "confidence": 0.91},
                "cacheable": {"type": "noul", "noul": 0.9 if ok else 0.1},
                "sub_category": {"type": "choice", "choice": sc, "confidence": 0.95},
            }
            return httpx.Response(200, json={"model": "typesafe/jev-1.14", "answers": ans})

        self.cli = httpx.AsyncClient(transport=httpx.MockTransport(_h))
        return self.cli

    async def get_system_settings(self, actor: UserPrincipal) -> _DOC:
        self.reads += 1
        if actor.id == _NONE.id:
            raise _DENIED
        return self.doc

    async def _perm(self, *args: object, account_id: object) -> None:
        del account_id
        if cast(UserPrincipal, args[2]).id != _ADMIN.id:
            raise _DENIED

    def install(self, mp: pytest.MonkeyPatch) -> _Harness:
        mp.setattr("polyweb.services.cache_admin.SettingsService", lambda _r: self)
        mp.setattr(f"{_MOD}.SettingsService", lambda _r: self)
        mp.setattr("polyweb.services.cache_admin.require_system_permission", self._perm)
        return self

    async def c(self, target: ca.CacheTestTarget, **kw: object) -> ca.CacheConnectionTestResponse:
        req = ca.CacheConnectionTestRequest.model_validate({"target": target, **kw})
        v = self if self.has_vault else None
        return await probes.test_connection(
            self.repo,
            v,
            self.actor,
            req,
            allow_private_endpoints=self.priv,
            vector_store=self.vstore,
            cache_db_path=self.db_path,
            http_client=self.cli,
        )

    async def q(self, query: str, **kw: object) -> ca.CacheClassifyResponse:
        req = ca.CacheClassifyRequest.model_validate({"query": query, **kw})
        v = self if self.has_vault else None
        return await probes.classify_query(
            self.repo, v, self.actor, req, allow_private_endpoints=self.priv, http_client=self.cli
        )


@pytest.mark.asyncio
async def test_build_embedding_adapter() -> None:
    b = probes.build_embedding_adapter
    assert b(backend=_EB.NONE) is None
    assert all(b(backend=_EB.TEI, base_url=u) is None for u in (None, " "))
    f1, f2 = b(backend=_EB.FASTEMBED), b(backend=_EB.FASTEMBED, model="m", dimensions=256)
    assert isinstance(f1, ce.FastEmbedAdapter) and f1.model == ce.DEFAULT_FASTEMBED_MODEL
    assert isinstance(f2, ce.FastEmbedAdapter) and (f2.model, f2.dimensions) == ("m", 256)
    async with httpx.AsyncClient() as cli:
        oa = b(backend=_EB.OPENAI_COMPAT, base_url="https://e.io/v1", model="m1", client=cli)
        assert isinstance(oa, ce.OpenAICompatibleEmbeddingAdapter)
    with pytest.raises(ValueError, match="private"):
        b(backend=_EB.TEI, base_url=_PRIV, allow_private_endpoints=False)
    for bkd, priv in ((_EB.NONE, cast(bool, 1)), (cast(cm.EmbeddingBackendKind, "bad"), True)):
        with pytest.raises(TypeError):
            b(backend=bkd, allow_private_endpoints=priv)


@pytest.mark.asyncio
async def test_connection_authz_ssrf_and_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = {f"cache.{s}.r0": f"sk-{s}" for s in ("embedding", "rerank", "qdrant", "classifier")}
    h = _Harness(_DOC(cache=_FULL_CFG), keys).install(monkeypatch)
    h.actor, h.priv = _RO, False
    async with h.http():
        ssrf_k = ("embedding_base_url", "rerank_base_url", "qdrant_url", "classifier_base_url")
        for tgt, key in zip(_TGT, ssrf_k, strict=True):
            with pytest.raises(AuthorizationDenied):
                await h.c(tgt, **{key: _PRIV})
        assert (h.reads, h.vreads, len(h.calls)) == (0, 0, 0)
        h.actor, h.priv = _ADMIN, cast(bool, 1)
        with pytest.raises(TypeError, match="allow_private_endpoints"):
            await h.c(_TGT.CLASSIFIER)
        h.priv = False
        assert "private" in (await h.c(_TGT.EMBEDDING, embedding_base_url=_PRIV)).detail
        h.has_vault = False
        assert "private" in (await h.c(_TGT.CLASSIFIER, classifier_base_url=_PRIV)).detail
        assert h.vreads == 0 and not h.calls
        h.has_vault = h.priv = True
        tb, lq = " \nTraceback (most recent call last):\n sk-qdrant", _Stub(kind=_VB.QDRANT)
        b1, e_rt = _Stub(boom=RuntimeError("x sk-in")), "Connection probe failed (RuntimeError)"
        for db, st, vs, ok_e, exp, cl_e in (
            ("c.db", b1, None, False, e_rt, 1),
            ("c.db", _Stub(detail="db ok"), lq, True, "db ok", 1),
            (None, _Stub(ok=True, detail="   "), None, True, "Connection probe succeeded", 0),
            (None, _Stub(ok=False, detail=tb), None, False, "Connection probe failed", 0),
        ):
            monkeypatch.setattr(f"{_MOD}.SQLiteVectorCacheStore", lambda _p, _s=st: _s)
            h.db_path, h.vstore = db, None if db and not vs else cast(_VS, vs or st)
            r = await h.c(_TGT.VECTOR_STORE, backend=_VB.SQLITE, qdrant_api_key=_S("sk-in"))
            assert (r.ok, r.detail, st.closed) == (ok_e, exp, cl_e)
        h.vstore = h.db_path = None
        rr_in = {"rerank_base_url": "https://alt.io", "rerank_api_key": _S("sk-in")}
        q_x = {"qdrant_url": "https://other-q.io:6333", "qdrant_collection": "c2"}
        for tgt, kw, hdr, val in (
            (_TGT.EMBEDDING, {}, _AUTH, "Bearer sk-embedding"),
            (_TGT.EMBEDDING, {"embedding_base_url": "https://other.io/v1"}, _AUTH, None),
            (_TGT.RERANK, {}, _AUTH, "Bearer sk-rerank"),
            (_TGT.RERANK, rr_in, _AUTH, "Bearer sk-in"),
            (_TGT.VECTOR_STORE, {"qdrant_collection": "c2"}, "api-key", "sk-qdrant"),
            (_TGT.VECTOR_STORE, q_x, "api-key", None),
            (_TGT.CLASSIFIER, {}, _AUTH, "Bearer sk-classifier"),
        ):
            r = await h.c(tgt, **kw)
            assert r.ok and h.calls[-1].headers.get(hdr) == val
            if tgt is _TGT.EMBEDDING and not kw:
                assert (r.detected_dimensions, r.dimension_mismatch) == (512, False)
        h.slots["cache.embedding.r0"] = "bad key"
        for tgt, kw, ok_e, sub in (
            (_TGT.EMBEDDING, {}, False, "whitespace"),
            (_TGT.EMBEDDING, {"embedding_backend": _EB.NONE}, False, "none"),
            (_TGT.RERANK, {"rerank_backend": _RB.NONE}, False, "none"),
            (_TGT.VECTOR_STORE, {"backend": _VB.SQLITE}, True, "SQLite"),
            (_TGT.CLASSIFIER, {"classifier_backend": _CB.HEURISTIC}, True, "heuristic"),
            (_TGT.CLASSIFIER, {"classifier_backend": _CB.SYSTEMONE_MOCK}, False, "systemone_mock"),
            (_TGT.CLASSIFIER, {"classifier_base_url": "https://evil.io"}, False, "API key"),
        ):
            r = await h.c(tgt, **kw)
            assert r.ok is ok_e and sub in r.detail
        no_u = {"embedding_base_url": None, "rerank_base_url": None, "qdrant_url": None}
        h.doc = _DOC(cache=_FULL_CFG.model_copy(update=no_u))
        for tgt in (_TGT.EMBEDDING, _TGT.RERANK, _TGT.VECTOR_STORE):
            assert not (await h.c(tgt)).ok
    for ok, d, m in ((True, 384, True), (False, None, False)):
        st = _Stub(ok=ok, dims=d)
        monkeypatch.setattr(f"{_MOD}.build_embedding_adapter", lambda _s=st, **_k: _s)
        r = await h.c(_TGT.EMBEDDING, embedding_backend=_EB.FASTEMBED)
        assert (r.ok, r.detected_dimensions, r.dimension_mismatch, st.closed) == (ok, d, m, 1)
    assert lq.closed == 0 and h.vwrites == 0


@pytest.mark.asyncio
async def test_classify_query_authz_jev_and_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(_DOC(cache=_FULL_CFG), {"cache.classifier.r0": "sk+jev/1"}).install(monkeypatch)
    for a, p, exc in ((_NONE, True, _AD), (_ADMIN, cast(bool, 1), TypeError), (_RO, True, _AD)):
        h.actor, h.priv = a, p
        with pytest.raises(exc):
            await h.q("what is tcp")
    for act, priv, has_v, url, q, op, bkd, sub in (
        (_RO, True, True, None, "what is quicksort", "search", _CB.HEURISTIC, ""),
        (_RO, True, True, None, "https://wikipedia.org/wiki/TCP", "fetch", _CB.HEURISTIC, ""),
        (_RO, True, True, None, "what is tcp", "search", _CB.SYSTEMONE_MOCK, "systemone_mock"),
        (_ADMIN, False, True, _PRIV, "what is tcp", "search", None, "private"),
        (_ADMIN, True, False, None, "what is tcp", "search", None, "not configured"),
    ):
        h.actor, h.priv, h.has_vault = act, priv, has_v
        h.doc = _DOC(cache=_FULL_CFG.model_copy(update={"classifier_base_url": url}))
        r = await h.q(q, operation=op, backend=bkd)
        assert r.source is _CB.HEURISTIC and sub in r.reason
    assert h.vreads == 0
    h.has_vault = True
    async with h.http():
        for m, q, op, src, ttl, note in (
            ("ok", "latest release", "fetch", _CB.SYSTEMONE_HTTP, 180, ""),
            ("sens", "my ssn", "search", _CB.SYSTEMONE_HTTP, 0, ""),
            ("503", "what is tcp", "search", _CB.HEURISTIC, -1, "HTTPStatusError"),
        ):
            h.jev = m
            r = await h.q(q, operation=op)
            assert r.source is src and note in r.reason
            if ttl >= 0:
                assert (r.recommended_ttl_seconds, r.cacheable) == (ttl, ttl > 0)
                assert r.model == "typesafe/jev-1.14" and r.inference_ms is not None
    base = classify_query_heuristic("latest", policy=cm.EffectiveCachePolicy())
    rsn = "ok sk+jev/1 sk%2Bjev%2F1 https://i.io/x"
    upd = {"recommended_ttl_seconds": 999_999, "source": _CB.SYSTEMONE_HTTP, "reason": rsn}
    stub, h.cli = _Stub(res=base.model_copy(update=upd)), None
    monkeypatch.setattr(f"{_MOD}.cc.build_query_classifier", lambda **_k: stub)
    rc = await h.q("release")
    assert (rc.recommended_ttl_seconds, rc.inference_ms, stub.closed) == (180, None, 1)
    assert "sk+jev/1" not in rc.reason and "sk%2Bjev%2F1" not in rc.reason and "[URL]" in rc.reason
