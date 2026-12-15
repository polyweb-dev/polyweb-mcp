"""Execution seam for experimental OpenRouter SystemOne Serper search-intent routing.

When a project opts in (``execution.serper_intent_routing_enabled = True``) and a
search targets Serper without an explicit ``provider_options.serper.search_type``,
this module classifies the query into one of the nine Google verticals and builds
a non-mutating copy of the request for ``SerperAdapter.search()``.

Disabled projects, non-Serper providers, Fetch operations, and requests with an
explicit ``search_type`` bypass classification with zero overhead.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from contextvars import ContextVar, Token
from typing import Protocol, cast, runtime_checkable
from uuid import UUID

from polyweb.adapters.search_intent_classifier import (
    SearchIntentClassifier,
    SearchIntentDecision,
    resolve_intent_endpoint_url,
)
from polyweb.configuration.config import get_settings
from polyweb.infrastructure.secrets import AsyncSecretStore
from polyweb.models.contracts import FetchRequest, FetchResponse, SearchRequest, SearchResponse
from polyweb.models.projects import ProjectContext
from polyweb.models.provider_names import ProviderName
from polyweb.models.provider_options import (
    SearchProviderOptions,
    SerperSearchOptions,
    SerperSearchType,
)
from polyweb.models.settings import SerperIntentRoutingPolicy
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.serper_intent_admin import resolve_runtime_serper_intent_secret
from polyweb.services.settings import project_serper_intent_policy

logger = logging.getLogger(__name__)

_SERPER_INTENT_POLICY: ContextVar[SerperIntentRoutingPolicy | None] = ContextVar(
    "polyweb_serper_intent_policy", default=None
)


@runtime_checkable
class SearchIntentClassifierProtocol(Protocol):
    """Minimal async protocol implemented by :class:`SearchIntentClassifier`."""

    async def classify(
        self,
        query: str,
        *,
        model: str = ...,
        min_confidence: float = ...,
        timeout_ms: int = ...,
        base_url: str | None = ...,
        api_key: str | None = ...,
    ) -> SearchIntentDecision: ...

    async def aclose(self) -> None: ...


def set_serper_intent_policy(
    policy: SerperIntentRoutingPolicy | None,
) -> Token[SerperIntentRoutingPolicy | None]:
    """Bind the current request's effective Serper intent-routing policy."""

    return _SERPER_INTENT_POLICY.set(policy)


def reset_serper_intent_policy(token: Token[SerperIntentRoutingPolicy | None]) -> None:
    """Restore the previous Serper intent-routing policy context."""

    _SERPER_INTENT_POLICY.reset(token)


def current_serper_intent_policy() -> SerperIntentRoutingPolicy | None:
    """Return the bound Serper intent-routing policy, or ``None`` when unbound."""

    return _SERPER_INTENT_POLICY.get()


def has_explicit_serper_search_type(request: SearchRequest) -> bool:
    """Return whether the caller explicitly supplied ``provider_options.serper.search_type``."""

    serper_opts = request.provider_options.serper if request.provider_options is not None else None
    return serper_opts is not None and "search_type" in serper_opts.model_fields_set


def with_serper_search_type(request: SearchRequest, search_type: SerperSearchType) -> SearchRequest:
    """Return a copy of ``request`` with ``provider_options.serper.search_type`` updated."""

    existing_options = request.provider_options
    existing_serper = existing_options.serper if existing_options is not None else None
    next_serper = (
        SerperSearchOptions(search_type=search_type)
        if existing_serper is None
        else existing_serper.model_copy(update={"search_type": search_type})
    )
    next_options = (
        SearchProviderOptions(serper=next_serper)
        if existing_options is None
        else existing_options.model_copy(update={"serper": next_serper})
    )
    return request.model_copy(update={"provider_options": next_options})


def attach_serper_intent_metadata[ResponseT: SearchResponse | FetchResponse](
    response: ResponseT,
    decision: SearchIntentDecision | None,
) -> ResponseT:
    """Attach ``provider_metadata['intent_routing']`` when intent routing ran."""

    if decision is None or not isinstance(response, SearchResponse):
        return response
    metadata = dict(response.provider_metadata) if response.provider_metadata is not None else {}
    metadata["intent_routing"] = {
        "enabled": True,
        "selected_search_type": decision.search_type,
        "confidence": decision.confidence,
        "model": decision.model,
        "latency_ms": round(decision.latency_ms, 1),
        "fallback_reason": decision.fallback_reason,
    }
    return cast(ResponseT, response.model_copy(update={"provider_metadata": metadata}))


async def apply_serper_intent_routing[RequestT: SearchRequest | FetchRequest](
    *,
    provider: str,
    request: RequestT,
    repository: SQLiteRepository,
    context: ProjectContext,
    account_id: UUID,
    get_classifier: Callable[[], SearchIntentClassifierProtocol],
    policy: SerperIntentRoutingPolicy | None = None,
    secret_store: AsyncSecretStore | None = None,
) -> tuple[RequestT, SearchIntentDecision | None]:
    """Optionally route a Serper search request to a vertical via OpenRouter SystemOne."""

    if provider != ProviderName.SERPER.value or not isinstance(request, SearchRequest):
        return request, None
    if has_explicit_serper_search_type(request):
        return request, None

    effective_policy = policy if policy is not None else current_serper_intent_policy()
    if effective_policy is None:
        try:
            effective_policy = await project_serper_intent_policy(
                repository, context, account_id=account_id
            )
        except Exception:
            logger.warning("serper intent routing policy could not be read; bypassing")
            return request, None
    if not effective_policy.enabled:
        return request, None

    started = time.perf_counter()
    try:
        classifier = get_classifier()
        allow_priv = getattr(classifier, "allow_private_endpoints", True)
        if not isinstance(allow_priv, bool):
            allow_priv = True
        if resolve_intent_endpoint_url(effective_policy.base_url, allow_private=allow_priv) is None:
            decision = SearchIntentDecision(
                search_type="search",
                confidence=0.0,
                model=effective_policy.model,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                fallback_reason="invalid_endpoint",
            )
            routed = with_serper_search_type(request, decision.search_type)
            return cast(RequestT, routed), decision
        resolved_api_key = await resolve_runtime_serper_intent_secret(
            secret_store,
            project_id=context.project_id,
            policy=effective_policy,
        )
        decision = await classifier.classify(
            query=request.query,
            model=effective_policy.model,
            min_confidence=effective_policy.min_confidence,
            timeout_ms=effective_policy.timeout_ms,
            base_url=effective_policy.base_url,
            api_key=resolved_api_key,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("serper intent classifier failed; failing open to search", exc_info=True)
        decision = SearchIntentDecision(
            search_type="search",
            confidence=0.0,
            model=effective_policy.model,
            latency_ms=(time.perf_counter() - started) * 1000.0,
            fallback_reason="classifier_error",
        )
    routed = with_serper_search_type(request, decision.search_type)
    return cast(RequestT, routed), decision


def build_default_intent_classifier(
    *, allow_private_endpoints: bool | None = None
) -> SearchIntentClassifier:
    """Create the default SystemOne/OpenRouter search-intent classifier."""

    allow_priv = (
        get_settings().cache_allow_private_endpoints
        if allow_private_endpoints is None
        else allow_private_endpoints
    )
    return SearchIntentClassifier(allow_private_endpoints=allow_priv)


__all__ = [
    "SearchIntentClassifierProtocol",
    "apply_serper_intent_routing",
    "attach_serper_intent_metadata",
    "build_default_intent_classifier",
    "current_serper_intent_policy",
    "has_explicit_serper_search_type",
    "reset_serper_intent_policy",
    "set_serper_intent_policy",
    "with_serper_search_type",
]
