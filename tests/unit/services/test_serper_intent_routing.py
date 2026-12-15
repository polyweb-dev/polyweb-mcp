"""Unit tests for Serper search-intent routing execution wiring."""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from polyweb.adapters.search_intent_classifier import SearchIntentDecision
from polyweb.models.contracts import (
    FetchRequest,
    SearchRequest,
    SearchResponse,
    SearchResult,
)
from polyweb.models.observability import ExecutionAttribution
from polyweb.models.projects import (
    HumanPrincipal,
    PermissionAction,
    ProjectContext,
)
from polyweb.models.provider_options import (
    ExaSearchOptions,
    SearchProviderOptions,
    SerperSearchOptions,
    SerperSearchType,
)
from polyweb.models.settings import SerperIntentRoutingPolicy
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.cache_policy import search_context_hash
from polyweb.services.execution_forward import ExecutionForwarder
from polyweb.services.search_intent_routing import (
    apply_serper_intent_routing,
    attach_serper_intent_metadata,
    has_explicit_serper_search_type,
    reset_serper_intent_policy,
    set_serper_intent_policy,
)


class _SpyIntentClassifier:
    """In-memory spy implementing SearchIntentClassifierProtocol."""

    def __init__(
        self, decision: SearchIntentDecision, *, allow_private_endpoints: bool = True
    ) -> None:
        self.decision = decision
        self.allow_private_endpoints = allow_private_endpoints
        self.calls: list[dict[str, Any]] = []

    async def classify(
        self,
        query: str,
        *,
        model: str = "typesafe/jev-1.14",
        min_confidence: float = 0.70,
        timeout_ms: int = 800,
        base_url: str | None = None,
        api_key: str | None = None,
    ) -> SearchIntentDecision:
        self.calls.append(
            {
                "query": query,
                "model": model,
                "min_confidence": min_confidence,
                "timeout_ms": timeout_ms,
                "base_url": base_url,
                "api_key": api_key,
            }
        )
        return self.decision

    async def aclose(self) -> None:
        return None


def _project_context() -> ProjectContext:
    return ProjectContext(
        account_id=uuid4(),
        project_id=uuid4(),
        principal=HumanPrincipal(user_id=uuid4(), session_id=uuid4()),
        effective_permissions=frozenset({PermissionAction.SEARCH_EXECUTE}),
    )


def _dummy_repo() -> SQLiteRepository:
    return cast(SQLiteRepository, object())


def _serper_response(metadata: dict[str, Any] | None = None) -> SearchResponse:
    return SearchResponse(
        query="latest AI news",
        provider="serper",
        results=[SearchResult(title="AI News", url="https://example.com/ai", snippet="Summary")],
        total_results=1,
        provider_metadata=metadata,
    )


async def test_disabled_policy_makes_zero_classifier_calls() -> None:
    spy = _SpyIntentClassifier(
        SearchIntentDecision(
            search_type="news", confidence=0.95, model="typesafe/jev-1.14", latency_ms=12.3
        )
    )
    request = SearchRequest(query="latest AI news")
    ctx = _project_context()
    token = set_serper_intent_policy(SerperIntentRoutingPolicy(enabled=False))
    try:
        effective_req, decision = await apply_serper_intent_routing(
            provider="serper",
            request=request,
            repository=_dummy_repo(),
            context=ctx,
            account_id=ctx.account_id,
            get_classifier=lambda: spy,
        )
    finally:
        reset_serper_intent_policy(token)

    assert spy.calls == []
    assert decision is None
    assert effective_req is request


@pytest.mark.parametrize("explicit_type", ["news", "search", "scholar"])
async def test_explicit_serper_search_type_bypasses_classifier_completely(
    explicit_type: SerperSearchType,
) -> None:
    spy = _SpyIntentClassifier(
        SearchIntentDecision(
            search_type="videos", confidence=0.99, model="typesafe/jev-1.14", latency_ms=10.0
        )
    )
    request = SearchRequest(
        query="latest AI news",
        provider_options=SearchProviderOptions(
            serper=SerperSearchOptions(search_type=explicit_type, gl="us")
        ),
    )
    ctx = _project_context()
    token = set_serper_intent_policy(SerperIntentRoutingPolicy(enabled=True))
    try:
        effective_req, decision = await apply_serper_intent_routing(
            provider="serper",
            request=request,
            repository=_dummy_repo(),
            context=ctx,
            account_id=ctx.account_id,
            get_classifier=lambda: spy,
        )
    finally:
        reset_serper_intent_policy(token)

    assert spy.calls == []
    assert decision is None
    assert effective_req is request
    assert effective_req.provider_options is not None
    assert effective_req.provider_options.serper is not None
    assert effective_req.provider_options.serper.search_type == explicit_type


async def test_enabled_implicit_search_routes_vertical_preserves_options_and_sets_metadata() -> (
    None
):
    spy = _SpyIntentClassifier(
        SearchIntentDecision(
            search_type="news",
            confidence=0.93,
            model="typesafe/jev-2.0",
            latency_ms=42.46,
            fallback_reason=None,
        )
    )
    request = SearchRequest(
        query="latest AI news",
        provider_options=SearchProviderOptions(
            serper=SerperSearchOptions(
                gl="de",
                hl="de",
                location="Berlin, Germany",
                tbs="qdr:w",
                page=2,
                autocorrect=False,
                ll="@52.52,13.40,14z",
            ),
            exa=ExaSearchOptions(type="fast"),
        ),
    )
    ctx = _project_context()
    policy = SerperIntentRoutingPolicy(
        enabled=True,
        model="typesafe/jev-2.0",
        min_confidence=0.75,
        timeout_ms=650,
    )
    token = set_serper_intent_policy(policy)
    try:
        effective_req, decision = await apply_serper_intent_routing(
            provider="serper",
            request=request,
            repository=_dummy_repo(),
            context=ctx,
            account_id=ctx.account_id,
            get_classifier=lambda: spy,
        )
    finally:
        reset_serper_intent_policy(token)

    assert spy.calls == [
        {
            "query": "latest AI news",
            "model": "typesafe/jev-2.0",
            "min_confidence": 0.75,
            "timeout_ms": 650,
            "base_url": None,
            "api_key": None,
        }
    ]
    assert decision is not None
    assert effective_req is not request
    # Original caller request must stay untouched.
    assert request.provider_options is not None
    assert request.provider_options.serper is not None
    assert request.provider_options.serper.search_type == "search"
    assert "search_type" not in request.provider_options.serper.model_fields_set

    # Routed copy sets search_type while preserving all other Serper and sibling options.
    assert effective_req.provider_options is not None
    assert effective_req.provider_options.exa == ExaSearchOptions(type="fast")
    routed_serper = effective_req.provider_options.serper
    assert routed_serper is not None
    assert routed_serper.search_type == "news"
    assert routed_serper.gl == "de"
    assert routed_serper.hl == "de"
    assert routed_serper.location == "Berlin, Germany"
    assert routed_serper.tbs == "qdr:w"
    assert routed_serper.page == 2
    assert routed_serper.autocorrect is False
    assert routed_serper.ll == "@52.52,13.40,14z"

    # Response metadata preserves existing provider_metadata and attaches intent_routing.
    response = attach_serper_intent_metadata(
        _serper_response({"search_type": "news", "credits": 1}), decision
    )
    assert response.provider_metadata == {
        "search_type": "news",
        "credits": 1,
        "intent_routing": {
            "enabled": True,
            "selected_search_type": "news",
            "confidence": 0.93,
            "model": "typesafe/jev-2.0",
            "latency_ms": 42.5,
            "fallback_reason": None,
        },
    }


async def test_enabled_without_provider_options_creates_serper_options_and_fail_open_metadata() -> (
    None
):
    spy = _SpyIntentClassifier(
        SearchIntentDecision(
            search_type="search",
            confidence=0.41,
            model="typesafe/jev-1.14",
            latency_ms=18.24,
            fallback_reason="low_confidence",
        )
    )
    request = SearchRequest(query="ambiguous term")
    ctx = _project_context()
    token = set_serper_intent_policy(SerperIntentRoutingPolicy(enabled=True))
    try:
        effective_req, decision = await apply_serper_intent_routing(
            provider="serper",
            request=request,
            repository=_dummy_repo(),
            context=ctx,
            account_id=ctx.account_id,
            get_classifier=lambda: spy,
        )
    finally:
        reset_serper_intent_policy(token)

    assert len(spy.calls) == 1
    assert decision is not None
    assert effective_req.provider_options is not None
    assert effective_req.provider_options.serper is not None
    assert effective_req.provider_options.serper.search_type == "search"

    response = attach_serper_intent_metadata(_serper_response(None), decision)
    assert response.provider_metadata == {
        "intent_routing": {
            "enabled": True,
            "selected_search_type": "search",
            "confidence": 0.41,
            "model": "typesafe/jev-1.14",
            "latency_ms": 18.2,
            "fallback_reason": "low_confidence",
        }
    }


async def test_non_serper_provider_and_fetch_never_invoke_classifier() -> None:
    spy = _SpyIntentClassifier(
        SearchIntentDecision(
            search_type="news", confidence=0.95, model="typesafe/jev-1.14", latency_ms=5.0
        )
    )
    ctx = _project_context()
    search_req = SearchRequest(query="latest AI news")
    fetch_req = FetchRequest(url="https://example.com/article")
    token = set_serper_intent_policy(SerperIntentRoutingPolicy(enabled=True))
    try:
        exa_req, exa_decision = await apply_serper_intent_routing(
            provider="exa",
            request=search_req,
            repository=_dummy_repo(),
            context=ctx,
            account_id=ctx.account_id,
            get_classifier=lambda: spy,
        )
        serper_fetch_req, fetch_decision = await apply_serper_intent_routing(
            provider="serper",
            request=fetch_req,
            repository=_dummy_repo(),
            context=ctx,
            account_id=ctx.account_id,
            get_classifier=lambda: spy,
        )
    finally:
        reset_serper_intent_policy(token)

    assert spy.calls == []
    assert exa_decision is None
    assert exa_req is search_req
    assert fetch_decision is None
    assert serper_fetch_req is fetch_req


async def test_execution_service_attempt_leg_routes_serper_and_attaches_metadata() -> None:
    from types import SimpleNamespace

    from polyweb.models.contracts import UsageOperation
    from polyweb.services.execution import ExecutionService

    spy = _SpyIntentClassifier(
        SearchIntentDecision(
            search_type="scholar",
            confidence=0.96,
            model="typesafe/jev-1.14-20261014",
            latency_ms=25.67,
            fallback_reason=None,
        )
    )
    seen_requests: list[SearchRequest] = []

    service = object.__new__(ExecutionService)
    service._repository = _dummy_repo()
    service._account_id = uuid4()
    service._intent_classifier = spy
    service._owns_intent_classifier = False

    async def fake_invoke_attempt(
        _leg: Any,
        req: SearchRequest,
        _operation: UsageOperation,
        *,
        attribution: ExecutionAttribution,
        candidates: int,
        deadline: float | None = None,
        timing: Any = None,
    ) -> SearchResponse:
        del attribution, candidates, deadline, timing
        seen_requests.append(req)
        assert req.provider_options is not None
        assert req.provider_options.serper is not None
        return _serper_response({"search_type": req.provider_options.serper.search_type})

    service._invoke_attempt = fake_invoke_attempt  # type: ignore[method-assign]

    ctx = _project_context()
    leg = SimpleNamespace(provider="serper", context=ctx)
    chain = SimpleNamespace(attempts=[], failed=[])
    attribution = ExecutionAttribution(
        project_id=ctx.project_id,
        actor_type=ctx.principal.actor_type,
        actor_id=ctx.principal.actor_id,
    )
    request = SearchRequest(query="transformer architecture arxiv paper")

    token = set_serper_intent_policy(SerperIntentRoutingPolicy(enabled=True))
    try:
        response = await service._attempt_leg(
            cast(Any, leg),
            request,
            UsageOperation.SEARCH,
            attribution=attribution,
            candidates=1,
            deadline=None,
            chain=cast(Any, chain),
        )
    finally:
        reset_serper_intent_policy(token)

    assert len(spy.calls) == 1
    assert len(seen_requests) == 1
    assert seen_requests[0].provider_options is not None
    assert seen_requests[0].provider_options.serper is not None
    assert seen_requests[0].provider_options.serper.search_type == "scholar"
    assert isinstance(response, SearchResponse)
    assert response.provider_metadata == {
        "search_type": "scholar",
        "intent_routing": {
            "enabled": True,
            "selected_search_type": "scholar",
            "confidence": 0.96,
            "model": "typesafe/jev-1.14-20261014",
            "latency_ms": 25.7,
            "fallback_reason": None,
        },
    }


def test_search_context_hash_isolates_serper_intent_routing_states() -> None:
    implicit_req = SearchRequest(query="transformer architecture arxiv paper")
    explicit_search_req = SearchRequest(
        query="transformer architecture arxiv paper",
        provider_options=SearchProviderOptions(serper=SerperSearchOptions(search_type="search")),
    )
    disabled = SerperIntentRoutingPolicy(enabled=False)
    enabled_default = SerperIntentRoutingPolicy(
        enabled=True, model="typesafe/jev-1.14", min_confidence=0.70
    )
    enabled_other_model = SerperIntentRoutingPolicy(
        enabled=True, model="typesafe/jev-2.0", min_confidence=0.70
    )
    enabled_other_threshold = SerperIntentRoutingPolicy(
        enabled=True, model="typesafe/jev-1.14", min_confidence=0.85
    )

    h_none = search_context_hash(implicit_req, provider_key="serper")
    h_disabled = search_context_hash(
        implicit_req, provider_key="serper", serper_intent_policy=disabled
    )
    h_enabled_implicit = search_context_hash(
        implicit_req, provider_key="serper", serper_intent_policy=enabled_default
    )
    h_enabled_explicit = search_context_hash(
        explicit_search_req, provider_key="serper", serper_intent_policy=enabled_default
    )
    h_other_model = search_context_hash(
        implicit_req, provider_key="serper", serper_intent_policy=enabled_other_model
    )
    h_other_threshold = search_context_hash(
        implicit_req, provider_key="serper", serper_intent_policy=enabled_other_threshold
    )

    assert h_none == h_disabled
    assert h_enabled_implicit != h_disabled
    assert h_enabled_implicit != h_enabled_explicit
    assert h_enabled_implicit != h_other_model
    assert h_enabled_implicit != h_other_threshold
    assert h_other_model != h_other_threshold
    # Explicit search_type="search" bypasses intent routing, so it matches disabled/unrouted.
    assert h_enabled_explicit == search_context_hash(
        explicit_search_req, provider_key="serper", serper_intent_policy=disabled
    )


async def test_execution_forwarder_preserves_unset_vs_explicit_serper_search_type() -> None:
    captured_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(req.content))
        return httpx.Response(200, json=_serper_response().model_dump(mode="json"))

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://authority"
    ) as client:
        forwarder = ExecutionForwarder("http://authority", client=client)

        implicit_req = SearchRequest(
            query="latest AI news",
            provider_options=SearchProviderOptions(serper=SerperSearchOptions(gl="us")),
        )
        await forwarder.search(implicit_req, credential=SecretStr("pw_test"))

        explicit_req = SearchRequest(
            query="latest AI news",
            provider_options=SearchProviderOptions(
                serper=SerperSearchOptions(search_type="search", gl="us")
            ),
        )
        await forwarder.search(explicit_req, credential=SecretStr("pw_test"))

    assert len(captured_bodies) == 2

    implicit_wire = captured_bodies[0]
    assert implicit_wire["providerOptions"]["serper"] == {"gl": "us"}
    rehydrated_implicit = SearchRequest.model_validate(implicit_wire)
    assert has_explicit_serper_search_type(rehydrated_implicit) is False
    assert rehydrated_implicit.provider_options is not None
    assert rehydrated_implicit.provider_options.serper is not None
    assert rehydrated_implicit.provider_options.serper.gl == "us"

    explicit_wire = captured_bodies[1]
    assert explicit_wire["providerOptions"]["serper"] == {"search_type": "search", "gl": "us"}
    rehydrated_explicit = SearchRequest.model_validate(explicit_wire)
    assert has_explicit_serper_search_type(rehydrated_explicit) is True


async def test_apply_serper_intent_routing_fails_open_on_errors_and_reraises_cancel() -> None:
    ctx = _project_context()
    request = SearchRequest(query="latest AI news")
    policy = SerperIntentRoutingPolicy(enabled=True, model="typesafe/jev-1.14")

    def broken_factory() -> Any:
        raise RuntimeError("classifier init boom")

    effective_req, decision = await apply_serper_intent_routing(
        provider="serper",
        request=request,
        repository=_dummy_repo(),
        context=ctx,
        account_id=ctx.account_id,
        get_classifier=broken_factory,
        policy=policy,
    )
    assert decision is not None
    assert decision.search_type == "search"
    assert decision.confidence == 0.0
    assert decision.model == "typesafe/jev-1.14"
    assert decision.fallback_reason == "classifier_error"
    assert effective_req.provider_options is not None
    assert effective_req.provider_options.serper is not None
    assert effective_req.provider_options.serper.search_type == "search"

    class _RaisingClassifier:
        def __init__(self, error: BaseException) -> None:
            self._error = error

        async def classify(self, *_args: Any, **_kwargs: Any) -> SearchIntentDecision:
            raise self._error

        async def aclose(self) -> None:
            return None

    effective_req2, decision2 = await apply_serper_intent_routing(
        provider="serper",
        request=request,
        repository=_dummy_repo(),
        context=ctx,
        account_id=ctx.account_id,
        get_classifier=lambda: _RaisingClassifier(ValueError("unexpected parse crash")),
        policy=policy,
    )
    assert decision2 is not None
    assert decision2.search_type == "search"
    assert decision2.fallback_reason == "classifier_error"
    assert effective_req2.provider_options is not None
    assert effective_req2.provider_options.serper is not None
    assert effective_req2.provider_options.serper.search_type == "search"

    with pytest.raises(asyncio.CancelledError):
        await apply_serper_intent_routing(
            provider="serper",
            request=request,
            repository=_dummy_repo(),
            context=ctx,
            account_id=ctx.account_id,
            get_classifier=lambda: _RaisingClassifier(asyncio.CancelledError()),
            policy=policy,
        )


async def test_apply_serper_intent_routing_resolves_vault_secret_and_enforces_origin_pin() -> None:
    from polyweb.models.serper_intent_admin import (
        project_serper_intent_vault_slot,
        system_serper_intent_vault_slot,
    )

    class _MemSecrets:
        def __init__(self, data: dict[str, str]) -> None:
            self._data = data

        async def get(self, name: str) -> str | None:
            return self._data.get(name)

        async def set(self, name: str, value: str) -> None:
            self._data[name] = value

        async def delete(self, name: str) -> None:
            self._data.pop(name, None)

    ctx = _project_context()
    request = SearchRequest(query="latest AI news")
    spy = _SpyIntentClassifier(
        SearchIntentDecision(
            search_type="news", confidence=0.95, model="typesafe/jev-1.14", latency_ms=10.0
        )
    )
    store = _MemSecrets(
        {
            project_serper_intent_vault_slot(ctx.project_id, 2): "proj-secret-r2",
            system_serper_intent_vault_slot(1): "sys-secret-r1",
        }
    )

    # 1. Matching project origin -> resolves project vault secret.
    policy_proj = SerperIntentRoutingPolicy(
        enabled=True,
        base_url="https://openrouter.ai",
        project_vault_revision=2,
        project_vault_origin="https://openrouter.ai:443",
        system_vault_revision=1,
    )
    await apply_serper_intent_routing(
        provider="serper",
        request=request,
        repository=_dummy_repo(),
        context=ctx,
        account_id=ctx.account_id,
        get_classifier=lambda: spy,
        policy=policy_proj,
        secret_store=cast(Any, store),
    )
    assert spy.calls[-1]["base_url"] == "https://openrouter.ai"
    assert spy.calls[-1]["api_key"] == "proj-secret-r2"

    # 2. Different origin (e.g., local keyless SystemOne) -> NEVER sends project OR system secret!
    policy_local = SerperIntentRoutingPolicy(
        enabled=True,
        base_url="http://localhost:8080",
        system_base_url=None,
        project_vault_revision=2,
        project_vault_origin="https://openrouter.ai:443",
        system_vault_revision=1,
    )
    await apply_serper_intent_routing(
        provider="serper",
        request=request,
        repository=_dummy_repo(),
        context=ctx,
        account_id=ctx.account_id,
        get_classifier=lambda: spy,
        policy=policy_local,
        secret_store=cast(Any, store),
    )
    assert spy.calls[-1]["base_url"] == "http://localhost:8080"
    assert spy.calls[-1]["api_key"] is None

    # 3. No project secret at rev 3, same origin as system -> falls back to system slot.
    policy_sys_fallback = SerperIntentRoutingPolicy(
        enabled=True,
        base_url=None,
        system_base_url=None,
        project_vault_revision=3,
        system_vault_revision=1,
    )
    await apply_serper_intent_routing(
        provider="serper",
        request=request,
        repository=_dummy_repo(),
        context=ctx,
        account_id=ctx.account_id,
        get_classifier=lambda: spy,
        policy=policy_sys_fallback,
        secret_store=cast(Any, store),
    )
    assert spy.calls[-1]["api_key"] == "sys-secret-r1"

    # 4. Private URL with allow_private_endpoints=False fails open BEFORE reading vault.
    reads = 0

    class _CountingStore:
        async def get(self, name: str) -> str | None:
            nonlocal reads
            reads += 1
            return "should-never-be-read"

    strict_spy = _SpyIntentClassifier(
        SearchIntentDecision(
            search_type="news", confidence=0.9, model="typesafe/jev-1.14", latency_ms=1.0
        ),
        allow_private_endpoints=False,
    )
    _, strict_dec = await apply_serper_intent_routing(
        provider="serper",
        request=request,
        repository=_dummy_repo(),
        context=ctx,
        account_id=ctx.account_id,
        get_classifier=lambda: strict_spy,
        policy=SerperIntentRoutingPolicy(
            enabled=True,
            base_url="http://127.0.0.1:8080",
            project_vault_revision=1,
            project_vault_origin="http://127.0.0.1:8080",
        ),
        secret_store=cast(Any, _CountingStore()),
    )
    assert strict_dec is not None and strict_dec.fallback_reason == "invalid_endpoint"
    assert reads == 0 and strict_spy.calls == []


def test_cache_context_hash_isolates_different_serper_intent_base_urls() -> None:
    req = SearchRequest(query="latest AI news")
    p_default = SerperIntentRoutingPolicy(enabled=True, base_url=None)
    p_local = SerperIntentRoutingPolicy(enabled=True, base_url="http://localhost:8080")
    assert search_context_hash(
        req, provider_key="serper", serper_intent_policy=p_default
    ) != search_context_hash(req, provider_key="serper", serper_intent_policy=p_local)
