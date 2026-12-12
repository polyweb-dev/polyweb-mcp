"""Unit tests for cache admin Pydantic wire contracts and boundary security validation."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import BaseModel, SecretStr, ValidationError

from polyweb.models import cache as cm
from polyweb.models import cache_admin as ca
from polyweb.models.settings import SystemCacheDefaults

_NOW = datetime(2026, 12, 12, 12, 0, 0, tzinfo=UTC)
_NAIVE = datetime(2026, 12, 12, 12, 0, 0)


def _rejects_fields(
    model_cls: type[BaseModel], base: Mapping[str, object], **bad_by_field: tuple[object, ...]
) -> None:
    for field, values in bad_by_field.items():
        for value in values:
            with pytest.raises(ValidationError):
                model_cls.model_validate({**base, field: value})


def test_enums_and_system_config_response_round_trip() -> None:
    targets = {"embedding", "rerank", "vector_store", "classifier"}
    assert {t.value for t in ca.CacheTestTarget} == targets
    assert {t.value for t in ca.CachePurgeTier} == {"search", "exact", "semantic", "fetch", "url"}

    resp = ca.CacheSystemConfigResponse(
        revision=2,
        config=SystemCacheDefaults(),
        embedding_fingerprint="  abcdef0123456789  ",
        secrets=ca.CacheSecretSlotsStatus(qdrant_configured=True, classifier_configured=True),
        namespace_reset_notice=True,
    )
    assert resp.embedding_fingerprint == "abcdef0123456789"
    assert ca.CacheSystemConfigResponse.model_validate_json(resp.model_dump_json()) == resp
    empty_resp = ca.CacheSystemConfigResponse(revision=0, config=SystemCacheDefaults())
    assert empty_resp.secrets.qdrant_configured is False

    rev_attr = "revision"
    with pytest.raises(ValidationError):
        setattr(resp, rev_attr, 3)
    _rejects_fields(
        ca.CacheSystemConfigResponse,
        {"revision": 0, "config": {}},
        revision=(-1, True),
        embedding_fingerprint=("   ", "fp\n1"),
        namespace_reset_notice=("true",),
        secrets=({"qdrant_configured": 1},),
        extra_field=(1,),
    )


@pytest.mark.parametrize("slot", ["qdrant", "embedding", "rerank", "classifier"])
def test_config_update_secret_hygiene_and_clear_set_exclusivity(slot: str) -> None:
    key_f, clr_f, raw = f"{slot}_api_key", f"clear_{slot}_api_key", "sk-secret-val-99"
    base: dict[str, object] = {"expected_revision": 1, "config": {}}

    ok_set = ca.CacheSystemConfigUpdate.model_validate({**base, key_f: f"  {raw}  "})
    stored = getattr(ok_set, key_f)
    assert isinstance(stored, SecretStr) and stored.get_secret_value() == raw
    assert raw not in repr(ok_set) and raw not in ok_set.model_dump_json()
    assert ca.CacheSystemConfigUpdate.model_validate(ok_set) == ok_set
    assert getattr(ca.CacheSystemConfigUpdate.model_validate({**base, key_f: None}), key_f) is None

    ok_clr = ca.CacheSystemConfigUpdate.model_validate({**base, key_f: "   ", clr_f: True})
    assert getattr(ok_clr, key_f) is None and getattr(ok_clr, clr_f) is True

    int_secret = 98765432109876
    bad_vals: tuple[object, ...] = (
        [raw],
        {"k": raw},
        int_secret,
        f"{raw}\r\nX: 1",
        f"{raw}\x7f",
        f"{raw}-é",
        f"{raw} p2",
        "k" * (ca.MAX_API_KEY_CHARS + 1),
        SecretStr(f"{raw}\n"),
    )
    redacted_payloads: tuple[tuple[object, tuple[str, ...] | None], ...] = (
        ({**base, key_f: raw, clr_f: True}, (clr_f,)),
        ({**base, key_f: raw, "config": {"qdrant_collection": "bad..slug"}}, ("config",)),
        ({key_f: raw}, None),
        ({key_f: [raw]}, None),
        ({key_f: {"k": raw}}, None),
        ({key_f: int_secret}, None),
        (raw, None),
        ([raw], None),
        *(({**base, key_f: v}, (key_f,)) for v in bad_vals),
    )
    for payload, expected_loc in redacted_payloads:
        with pytest.raises(ValidationError) as err:
            ca.CacheSystemConfigUpdate.model_validate(payload)
        errs = err.value.errors()
        for token in (raw, str(int_secret)):
            assert token not in str(err.value)
            assert token not in repr(errs)
            assert token not in err.value.json()
        if expected_loc is not None:
            assert errs[0]["loc"] == expected_loc

    for conn_payload in ({key_f: [raw]}, {key_f: {"k": raw}}, {key_f: int_secret}, raw):
        with pytest.raises(ValidationError) as conn_err:
            ca.CacheConnectionTestRequest.model_validate(conn_payload)
        conn_errs = conn_err.value.errors()
        for token in (raw, str(int_secret)):
            assert token not in str(conn_err.value)
            assert token not in repr(conn_errs)
            assert token not in conn_err.value.json()

    _rejects_fields(
        ca.CacheSystemConfigUpdate,
        base,
        expected_revision=(True, -1),
        config=({"qdrant_collection": "bad..slug"},),
        unexpected=(True,),
        **{clr_f: ("true",)},
    )


def test_connection_test_request_and_response_boundaries() -> None:
    req = ca.CacheConnectionTestRequest(
        target=ca.CacheTestTarget.EMBEDDING,
        backend=cm.CacheBackendKind.QDRANT,
        qdrant_url="  http://127.0.0.1:6333/  ",
        qdrant_collection="  polyweb_semantic_cache.v1-a  ",
        qdrant_api_key=SecretStr(" sk-qdrant "),
        embedding_backend=cm.EmbeddingBackendKind.OPENAI_COMPAT,
        embedding_base_url="https://api.example.com/v1/",
        embedding_model="  text-embedding-3-small  ",
        embedding_dimensions=512,
        rerank_backend=cm.RerankBackendKind.TEI,
        rerank_base_url="   ",
        rerank_model="   ",
        classifier_backend=cm.ClassifierBackendKind.SYSTEMONE_HTTP,
        classifier_base_url="https://openrouter.ai/",
        classifier_model="",
    )
    assert req.qdrant_url == "http://127.0.0.1:6333" and req.rerank_base_url is None
    assert req.qdrant_collection == "polyweb_semantic_cache.v1-a"
    assert req.embedding_base_url == "https://api.example.com/v1"
    assert req.embedding_model == "text-embedding-3-small"
    assert req.rerank_model is None and req.classifier_model is None
    req_none = {"target": "classifier", "classifier_model": None}
    assert ca.CacheConnectionTestRequest.model_validate(req_none).classifier_model is None
    assert req.qdrant_api_key and req.qdrant_api_key.get_secret_value() == "sk-qdrant"
    _rejects_fields(
        ca.CacheConnectionTestRequest,
        {"target": "embedding"},
        qdrant_url=("http://169.254.169.254/latest/meta-data", "http://127.0.0.1:6333\r\n"),
        embedding_base_url=("http://metadata.google.internal",),
        rerank_base_url=("ftp://rerank.example.com",),
        classifier_base_url=("http://user:pass@openrouter.ai",),
        qdrant_collection=("bad..collection", "polyweb\n", "poly web", "   ", "-leading-dash"),
        embedding_model=("m" * (ca.MAX_MODEL_ID_CHARS + 1),),
        rerank_model=("bad\x00model",),
        classifier_model=("bad\u2028model",),
        embedding_dimensions=(63, 4097, True),
        classifier_api_key=("sk-bad\ntoken", ["sk-bad"], {"k": "sk-bad"}, 12345),
        extra=("nope",),
    )

    resp = ca.CacheConnectionTestResponse(
        target=ca.CacheTestTarget.EMBEDDING,
        ok=True,
        latency_ms=-0.0,
        detail="  Embedding adapter ready  ",
        detected_dimensions=512,
        configured_dimensions=512,
        tested_at=_NOW,
    )
    assert math.copysign(1.0, resp.latency_ms) == 1.0 and resp.detail == "Embedding adapter ready"
    assert ca.CacheConnectionTestResponse.model_validate_json(resp.model_dump_json()) == resp
    _rejects_fields(
        ca.CacheConnectionTestResponse,
        {"target": "embedding", "ok": True, "latency_ms": 12.5, "detail": "ok", "tested_at": _NOW},
        ok=("true",),
        dimension_mismatch=(1,),
        latency_ms=(-0.1, True, "12.5", float("nan"), float("inf"), 10**400, None),
        detail=("   ", "bad\ndetail"),
        detected_dimensions=(0,),
        configured_dimensions=(True,),
        tested_at=(_NAIVE,),
        extra=(1,),
    )


def test_classify_request_and_response_volatility_invariants() -> None:
    req = ca.CacheClassifyRequest(
        query="  what is\n\tbinary search  ",
        backend=cm.ClassifierBackendKind.SYSTEMONE_HTTP,
        operation="fetch",
    )
    assert req.query == "what is\n\tbinary search"
    assert ca.CacheClassifyRequest(query="x" * ca.MAX_CLASSIFY_QUERY_CHARS).operation == "search"
    _rejects_fields(
        ca.CacheClassifyRequest,
        {"query": "ok"},
        query=("", "   ", "\n\t ", "hello\x00world", "hello\rworld", "x" * 8_193),
        operation=("crawl",),
        extra=(1,),
    )

    base: dict[str, object] = {
        "category": "evergreen",
        "recommended_ttl_seconds": 300,
        "confidence": 1,
        "source": "systemone_http",
        "reason": "  Timeless  ",
        "cacheable": True,
    }
    evergreen = ca.CacheClassifyResponse.model_validate(base)
    assert evergreen.reason == "Timeless" and evergreen.cacheable is True
    rt_in = {**base, "category": "realtime", "recommended_ttl_seconds": 0, "cacheable": False}
    realtime = ca.CacheClassifyResponse.model_validate(
        {**rt_in, "source": "heuristic", "inference_ms": None}
    )
    assert realtime.inference_ms is None
    assert ca.CacheClassifyResponse.model_validate_json(realtime.model_dump_json()) == realtime

    jev_in = {**base, "recommended_ttl_seconds": 0, "cacheable": False, "inference_ms": 42.5}
    jev_pii = ca.CacheClassifyResponse.model_validate(
        {**jev_in, "sub_category": "  sensitive_or_pii  ", "cacheable_score": 0.1, "model": " m1 "}
    )
    assert jev_pii.sub_category == "sensitive_or_pii" and jev_pii.model == "m1"

    bad_combos = (
        ("realtime", 60, True),
        ("realtime", 0, True),
        ("realtime", 60, False),
        ("dynamic", 0, True),
        ("evergreen", 300, False),
    )
    for cat, ttl, cacheable in bad_combos:
        with pytest.raises(ValidationError):
            ca.CacheClassifyResponse.model_validate(
                {**base, "category": cat, "recommended_ttl_seconds": ttl, "cacheable": cacheable}
            )
    _rejects_fields(
        ca.CacheClassifyResponse,
        base,
        confidence=(1.1, float("nan"), True),
        inference_ms=(-1.0,),
        cacheable_score=(1.2,),
        cacheable=("true",),
        sub_category=("   ",),
        model=("bad\rmodel",),
        reason=("   ",),
    )


def test_entries_pin_and_invalidate_contracts() -> None:
    entry = cm.CacheEntrySummary(
        entry_id="e1",
        kind="search",
        scope="account:default",
        provider="brave",
        label="python",
        category=cm.CacheVolatilityTier.EVERGREEN,
        pinned=False,
        hit_count=3,
        payload_bytes=512,
        created_at=_NOW,
        expires_at=_NOW + timedelta(hours=1),
        last_accessed_at=_NOW,
        age_seconds=5,
    )
    listing = ca.CacheEntryListResponse(items=[entry], total=5)
    assert ca.CacheEntryListResponse.model_validate_json(listing.model_dump_json()) == listing
    assert ca.CacheEntryListResponse().total == 0
    _rejects_fields(ca.CacheEntryListResponse, {"items": [entry]}, total=(0, True))

    pin = ca.CachePinRequest(pinned=True)
    assert ca.CachePinRequest.model_validate_json(pin.model_dump_json()) == pin
    _rejects_fields(ca.CachePinRequest, {"pinned": True}, pinned=(1, "true"), extra=(1,))

    inv_req = ca.CacheInvalidateRequest(
        category=cm.CacheVolatilityTier.DYNAMIC,
        tier=ca.CachePurgeTier.FETCH,
        url_prefix="  https://docs.python.org/3/100%  ",
        include_pinned=True,
    )
    assert inv_req.url_prefix == "https://docs.python.org/3/100%"
    assert ca.CacheInvalidateRequest(url_prefix="https://[::1]:8080/p").url_prefix is not None
    assert ca.CacheInvalidateRequest().url_prefix is None
    bad_prefixes = (
        "   ",
        "https://example.com\n",
        "https://example.com/a b",
        "ftp://a.com",
        "https://",
        "https://:80/foo",
        "https://example.com:abc/foo",
        "https://example.com:0/foo",
        "https://example.com:/foo",
        "https://user:pass@example.com",
        "https://@example.com/path",
        "https://example.com/path#frag",
        "https://example.com/path#",
    )
    _rejects_fields(
        ca.CacheInvalidateRequest,
        {},
        url_prefix=bad_prefixes,
        include_pinned=("true",),
        expired_only=(0,),
        tier=("unknown",),
    )

    inv_resp = ca.CacheInvalidateResponse(
        exact_removed=4, document_removed=2, vector_removed=4, freed_bytes=4096, ran_at=_NOW
    )
    assert ca.CacheInvalidateResponse.model_validate_json(inv_resp.model_dump_json()) == inv_resp
    _rejects_fields(
        ca.CacheInvalidateResponse,
        {"ran_at": _NOW},
        exact_removed=(-1,),
        vector_removed=(True,),
        ran_at=(_NAIVE,),
    )
