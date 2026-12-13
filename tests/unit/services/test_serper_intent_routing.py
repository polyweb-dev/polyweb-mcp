"""Unit tests for Serper search-intent routing execution wiring."""

from __future__ import annotations

from typing import Any, cast
from uuid import uuid4

import pytest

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
from polyweb.services.search_intent_routing import (
    apply_serper_intent_routing,
    attach_serper_intent_metadata,
    reset_serper_intent_policy,
    set_serper_intent_policy,
)


class _SpyIntentClassifier:
    """In-memory spy implementing SearchIntentClassifierProtocol."""

    def __init__(self, decision: SearchIntentDecision) -> None:
        self.decision = decision
        self.calls: list[dict[str, Any]] = []

    async def classify(
        self,
        query: str,
        *,
        model: str = "typesafe/jev-1.14",
        min_confidence: float = 0.70,
        timeout_ms: int = 800,
    ) -> SearchIntentDecision:
        self.calls.append(
            {
                "query": query,
                "model": model,
                "min_confidence": min_confidence,
                "timeout_ms": timeout_ms,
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

    from polyweb.infrastructure.observability import NO_OP_OBSERVABILITY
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
    ) -> SearchResponse:
        del attribution, candidates, deadline
        seen_requests.append(req)
        assert req.provider_options is not None
        assert req.provider_options.serper is not None
        return _serper_response({"search_type": req.provider_options.serper.search_type})

    service._invoke_attempt = fake_invoke_attempt  # type: ignore[method-assign]

    ctx = _project_context()
    leg = SimpleNamespace(provider="serper", context=ctx)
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
            observable=NO_OP_OBSERVABILITY,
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
