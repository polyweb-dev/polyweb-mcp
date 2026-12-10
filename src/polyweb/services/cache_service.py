"""Tiered search & fetch cache orchestration service (L1 exact, L2 hook, L3 URL).

Sits inside ``ExecutionService`` after live AuthN/AuthZ and binding/usability
verification and *before* the ``ExecutionAuthority`` queue and
``LimitRepository`` budget debit. Cache hits debit zero upstream quota and zero
USD, record a 0-unit ``UsageEvent(unit_kind=FREE)`` with ``trace_id`` and
``estimated_savings_usd``, emit an OTel ``polyweb.cache.lookup`` span, and fail
open on any cache store error or timeout.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from polyweb.infrastructure.observability import current_observability
from polyweb.infrastructure.singleflight import SingleFlightCoalescer
from polyweb.infrastructure.trace_payloads import _annotate_root
from polyweb.models.cache import (
    CacheCleanupResult,
    CacheEventRecord,
    CacheHitTier,
    CachePolicyDecision,
    CacheVolatilityTier,
    DocumentCacheEntry,
    EffectiveCachePolicy,
    ExactCacheEntry,
    compute_age_seconds,
)
from polyweb.models.contracts import (
    CostSource,
    FetchRequest,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    UnitKind,
    UsageCost,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.observability import (
    ExecutionAttribution,
    TraceSpanName,
)
from polyweb.models.provider_limits import AuthMode
from polyweb.persistence.cache.protocols import CacheStoreBundle
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services.cache_policy import (
    canonical_fetch_url,
    classify_query_heuristic,
    document_fetch_key,
    evaluate_fetch_policy,
    evaluate_search_policy,
    exact_search_key,
    fetch_extraction_profile_hash,
    is_cacheable_fetch_response,
    is_cacheable_search_response,
    normalize_query,
    search_context_hash,
    slice_fetch_response,
    slice_search_response,
    stamp_fetch_cache_info,
    stamp_search_cache_info,
)
from polyweb.services.usage_cost import usage_cost

logger = logging.getLogger(__name__)

_TOUCH_FLUSH_INTERVAL_SECONDS = 5.0
_TOUCH_BATCH_MAX = 64


@dataclass(frozen=True)
class SemanticLookupOutcome:
    """Outcome from an optional Phase 2 semantic/BM25/hybrid lookup provider."""

    entry: ExactCacheEntry
    tier: CacheHitTier
    similarity: float | None = None
    model_inference_ms: float = 0.0


class SemanticEngineHook:
    """Optional Phase 2 seam attached to :class:`CacheService` for L2 + classification."""

    async def lookup(
        self,
        *,
        request: SearchRequest,
        policy: EffectiveCachePolicy,
        decision: CachePolicyDecision,
        context_hash: str,
        now: datetime,
    ) -> tuple[SemanticLookupOutcome | None, float]:
        del request, policy, decision, context_hash, now
        return None, 0.0

    async def index_entry(
        self,
        *,
        entry: ExactCacheEntry,
        policy: EffectiveCachePolicy,
        response: SearchResponse,
    ) -> None:
        del entry, policy, response

    async def delete_exact_keys(
        self,
        exact_keys: list[str],
        *,
        policy: EffectiveCachePolicy | None = None,
    ) -> int:
        del exact_keys, policy
        return 0

    async def aclose(self) -> None:
        return None


class CacheService:
    """Coordinates L1 exact search, L3 canonical URL fetch, singleflight, and metrics."""

    def __init__(
        self,
        bundle: CacheStoreBundle,
        *,
        repository: SQLiteRepository | None = None,
        semantic_engine: SemanticEngineHook | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._bundle = bundle
        self._store = bundle.store
        self._repository = repository
        self._semantic = semantic_engine
        self._clock = clock or (lambda: datetime.now(UTC))
        self._singleflight = SingleFlightCoalescer()
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._exact_touches: dict[str, tuple[datetime, int]] = {}
        self._doc_touches: dict[str, tuple[datetime, int]] = {}
        self._last_touch_flush = time.monotonic()
        self._sweeper_task: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def bundle(self) -> CacheStoreBundle:
        return self._bundle

    @property
    def semantic(self) -> SemanticEngineHook | None:
        return self._semantic

    def set_semantic_engine(self, engine: SemanticEngineHook | None) -> None:
        self._semantic = engine

    def start_periodic_cleanup(
        self,
        policy_loader: Callable[[], Awaitable[EffectiveCachePolicy]],
    ) -> None:
        """Start one lightweight background cleanup loop if not already running."""

        if self._sweeper_task is not None and not self._sweeper_task.done():
            return

        async def _loop() -> None:
            while not self._closed:
                interval = 300
                try:
                    policy = await policy_loader()
                    interval = max(10, policy.cleanup_interval_seconds)
                except Exception:
                    policy = EffectiveCachePolicy()
                await asyncio.sleep(interval)
                if self._closed:
                    break
                with suppress(Exception):
                    await self.run_cleanup(policy=policy)

        self._sweeper_task = asyncio.create_task(_loop(), name="polyweb-cache-sweeper")

    async def delete_entry(
        self,
        *,
        entry_id: str,
        project_id: UUID | None,
        account_id: UUID,
        policy: EffectiveCachePolicy | None = None,
    ) -> bool:
        """Delete one cached entry and its vector pointer, if any."""

        removed = await self._store.delete_entry(
            entry_id=entry_id,
            project_id=project_id,
            account_id=account_id,
        )
        if removed and self._semantic is not None:
            with suppress(Exception):
                await self._semantic.delete_exact_keys([entry_id], policy=policy)
        return removed

    async def aclose(self) -> None:
        """Drain singleflight flights, background tasks, and touches before closing stores."""

        self._closed = True
        if self._sweeper_task is not None:
            self._sweeper_task.cancel()
            with suppress(Exception, asyncio.CancelledError):
                await self._sweeper_task
            self._sweeper_task = None
        with suppress(Exception):
            await self._singleflight.aclose()
        tasks = list(self._background_tasks)
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=2.0)
            del done
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        with suppress(Exception):
            await self.flush_touches()
        if self._semantic is not None:
            with suppress(Exception):
                await self._semantic.aclose()
        await self._bundle.aclose()

    # ------------------------------------------------------------ search flow

    async def execute_search(
        self,
        request: SearchRequest,
        *,
        policy: EffectiveCachePolicy,
        account_id: UUID,
        attribution: ExecutionAttribution,
        provider_key: str,
        upstream: Callable[[], Awaitable[SearchResponse]],
    ) -> SearchResponse:
        """Serve L1/L2 search cache or coalesce upstream misses and write through."""

        now = self._clock()
        decision = evaluate_search_policy(
            request, policy=policy, account_id=account_id, project_id=attribution.project_id
        )
        if not decision.allow_read and not decision.allow_write:
            response = await upstream()
            if policy.cache_enabled:
                self._schedule_event(
                    CacheEventRecord(
                        project_id=attribution.project_id,
                        account_id=account_id,
                        operation=UsageOperation.SEARCH.value,
                        provider=response.provider,
                        tier=CacheHitTier.BYPASS,
                        hit=False,
                        bypass_reason=decision.bypass_reason,
                        category=decision.category,
                        lookup_ms=0.0,
                        observed_at=now,
                    )
                )
            stamped = stamp_search_cache_info(
                response,
                cached=False,
                tier=CacheHitTier.BYPASS,
                now=now,
                category=decision.category,
                bypass_reason=decision.bypass_reason,
            )
            _annotate_root(current_observability(), request, stamped)
            return stamped

        norm_q = normalize_query(request.query)
        ctx_hash = search_context_hash(request, provider_key=provider_key)
        keys_by_scope = {
            scope: exact_search_key(scope=scope, normalized_query=norm_q, context_hash=ctx_hash)
            for scope in decision.read_scopes
        }
        write_key = exact_search_key(
            scope=decision.write_scope, normalized_query=norm_q, context_hash=ctx_hash
        )

        # Callers requesting fresh reads (no_cache / max_age=0 / live) never
        # join singleflight so they always execute fresh upstream I/O.
        if not decision.allow_read:
            u0 = time.perf_counter()
            raw_response = await upstream()
            upstream_ms = (time.perf_counter() - u0) * 1000.0
            await self._finalize_search_upstream(
                request=request,
                raw_response=raw_response,
                policy=policy,
                decision=decision,
                write_key=write_key,
                norm_q=norm_q,
                context_hash=ctx_hash,
                account_id=account_id,
                attribution=attribution,
                now=now,
                lookup_ms=0.0,
                infer_ms=0.0,
                upstream_ms=upstream_ms,
            )
            stamped = stamp_search_cache_info(
                raw_response,
                cached=False,
                tier=CacheHitTier.BYPASS,
                now=now,
                ttl_seconds=decision.effective_ttl_seconds,
                category=decision.category,
                bypass_reason=decision.bypass_reason,
            )
            _annotate_root(current_observability(), request, stamped)
            return stamped

        t0 = time.perf_counter()
        hit_response, infer_ms = await self._lookup_search(
            request=request,
            policy=policy,
            decision=decision,
            keys_by_scope=keys_by_scope,
            context_hash=ctx_hash,
            now=now,
            account_id=account_id,
            attribution=attribution,
        )
        lookup_ms = (time.perf_counter() - t0) * 1000.0
        if hit_response is not None:
            return hit_response

        # Scope singleflight by project_id so projects never share upstream errors
        # or credential/quota billing under CacheScope.ACCOUNT. Write-through and
        # miss telemetry run inside the flight so leader cancellation never drops
        # cache writes while followers wait.
        flight_key = f"search:{attribution.project_id}:{write_key}:{request.limit}"

        async def _run_flight() -> tuple[SearchResponse, bool]:
            u0 = time.perf_counter()
            raw = await upstream()
            upstream_ms = (time.perf_counter() - u0) * 1000.0
            cacheable = await self._finalize_search_upstream(
                request=request,
                raw_response=raw,
                policy=policy,
                decision=decision,
                write_key=write_key,
                norm_q=norm_q,
                context_hash=ctx_hash,
                account_id=account_id,
                attribution=attribution,
                now=now,
                lookup_ms=lookup_ms,
                infer_ms=infer_ms,
                upstream_ms=upstream_ms,
            )
            return raw, cacheable

        (raw_response, cacheable), coalesced = await self._singleflight.do(flight_key, _run_flight)

        if coalesced and cacheable:
            return self._finish_search_hit(
                sliced=slice_search_response(raw_response, limit=request.limit),
                request=request,
                tier=CacheHitTier.EXACT,
                cached_at=now,
                ttl_seconds=decision.effective_ttl_seconds,
                category=decision.category,
                savings=_estimate_response_cost_usd(raw_response),
                now=now,
                lookup_ms=lookup_ms,
                infer_ms=infer_ms,
                account_id=account_id,
                attribution=attribution,
                coalesced=True,
            )

        stamped = stamp_search_cache_info(
            slice_search_response(raw_response, limit=request.limit) if coalesced else raw_response,
            cached=False,
            tier=CacheHitTier.MISS,
            now=now,
            ttl_seconds=decision.effective_ttl_seconds,
            category=decision.category,
            bypass_reason=decision.bypass_reason,
            model_inference_ms=round(infer_ms, 3) if infer_ms > 0 else None,
        )
        _annotate_root(current_observability(), request, stamped)
        return stamped

    async def _finalize_search_upstream(
        self,
        *,
        request: SearchRequest,
        raw_response: SearchResponse,
        policy: EffectiveCachePolicy,
        decision: CachePolicyDecision,
        write_key: str,
        norm_q: str,
        context_hash: str,
        account_id: UUID,
        attribution: ExecutionAttribution,
        now: datetime,
        lookup_ms: float,
        infer_ms: float,
        upstream_ms: float,
    ) -> bool:
        self._schedule_event(
            CacheEventRecord(
                project_id=attribution.project_id,
                account_id=account_id,
                operation=UsageOperation.SEARCH.value,
                provider=raw_response.provider,
                tier=CacheHitTier.MISS if decision.allow_read else CacheHitTier.BYPASS,
                hit=False,
                bypass_reason=decision.bypass_reason,
                category=decision.category,
                lookup_ms=round(lookup_ms, 3),
                model_inference_ms=round(infer_ms, 3),
                upstream_ms=round(upstream_ms, 3),
                query_preview=request.query[:120],
                observed_at=now,
            )
        )
        cacheable = decision.allow_write and is_cacheable_search_response(raw_response)
        if cacheable:
            return await self._write_search_entry(
                request=request,
                response=raw_response,
                policy=policy,
                decision=decision,
                write_key=write_key,
                norm_q=norm_q,
                context_hash=context_hash,
                account_id=account_id,
                attribution=attribution,
                now=now,
            )
        return False

    async def _lookup_search(
        self,
        *,
        request: SearchRequest,
        policy: EffectiveCachePolicy,
        decision: CachePolicyDecision,
        keys_by_scope: dict[str, str],
        context_hash: str,
        now: datetime,
        account_id: UUID,
        attribution: ExecutionAttribution,
    ) -> tuple[SearchResponse | None, float]:
        obs = current_observability()
        infer_ms = 0.0
        timeout_s = max(0.02, policy.lookup_timeout_ms / 1000.0)
        with obs.span(TraceSpanName.CACHE_LOOKUP, attributes={"polyweb.operation.name": "search"}):
            t0 = time.perf_counter()
            try:
                async with asyncio.timeout(timeout_s):
                    entry = await self._store.get_exact(
                        scopes=decision.read_scopes,
                        cache_key_by_scope=keys_by_scope,
                        now=now,
                    )
                    if entry is not None and entry.cached_limit >= request.limit:
                        lookup_ms = (time.perf_counter() - t0) * 1000.0
                        resp = self._materialize_search_hit(
                            entry=entry,
                            request=request,
                            tier=CacheHitTier.EXACT,
                            similarity=None,
                            now=now,
                            lookup_ms=lookup_ms,
                            infer_ms=0.0,
                            account_id=account_id,
                            attribution=attribution,
                        )
                        return resp, 0.0
                    if decision.allow_semantic and self._semantic is not None:
                        outcome, infer_ms = await self._semantic.lookup(
                            request=request,
                            policy=policy,
                            decision=decision,
                            context_hash=context_hash,
                            now=now,
                        )
                        if outcome is not None and outcome.entry.cached_limit >= request.limit:
                            lookup_ms = (time.perf_counter() - t0) * 1000.0
                            resp = self._materialize_search_hit(
                                entry=outcome.entry,
                                request=request,
                                tier=outcome.tier,
                                similarity=outcome.similarity,
                                now=now,
                                lookup_ms=lookup_ms,
                                infer_ms=infer_ms,
                                account_id=account_id,
                                attribution=attribution,
                            )
                            return resp, infer_ms
            except TimeoutError:
                logger.warning(
                    "search cache lookup timed out after %d ms; failing open",
                    policy.lookup_timeout_ms,
                )
            except Exception:
                logger.warning("search cache lookup failed; failing open", exc_info=True)
        return None, infer_ms

    def _materialize_search_hit(
        self,
        *,
        entry: ExactCacheEntry,
        request: SearchRequest,
        tier: CacheHitTier,
        similarity: float | None,
        now: datetime,
        lookup_ms: float,
        infer_ms: float,
        account_id: UUID,
        attribution: ExecutionAttribution,
    ) -> SearchResponse:
        stored = SearchResponse.model_validate_json(entry.payload_json)
        self._buffer_exact_touch(entry.cache_key, now)
        return self._finish_search_hit(
            sliced=slice_search_response(stored, limit=request.limit),
            request=request,
            tier=tier,
            cached_at=entry.created_at,
            ttl_seconds=max(0, int((entry.expires_at - entry.created_at).total_seconds())),
            category=entry.category,
            savings=entry.estimated_unit_cost_usd,
            now=now,
            lookup_ms=lookup_ms,
            infer_ms=infer_ms,
            account_id=account_id,
            attribution=attribution,
            similarity=similarity,
            matched_query=entry.raw_query if tier is not CacheHitTier.EXACT else None,
            clear_waterfall=True,
        )

    def _finish_search_hit(
        self,
        *,
        sliced: SearchResponse,
        request: SearchRequest,
        tier: CacheHitTier,
        cached_at: datetime,
        ttl_seconds: int,
        category: CacheVolatilityTier,
        savings: Decimal,
        now: datetime,
        lookup_ms: float,
        infer_ms: float,
        account_id: UUID,
        attribution: ExecutionAttribution,
        similarity: float | None = None,
        matched_query: str | None = None,
        coalesced: bool = False,
        clear_waterfall: bool = False,
    ) -> SearchResponse:
        hit_usage = _build_hit_usage(
            provider=sliced.provider,
            operation=UsageOperation.SEARCH,
            tier=tier,
            category=category,
            age_seconds=compute_age_seconds(cached_at, now),
            savings=savings,
            lookup_ms=lookup_ms,
            now=now,
            coalesced=coalesced,
        )
        updates: dict[str, Any] = {"query": request.query, "usage": hit_usage}
        if clear_waterfall:
            updates["waterfall"] = []
        stamped = stamp_search_cache_info(
            sliced.model_copy(update=updates),
            cached=True,
            tier=tier,
            now=now,
            cached_at=cached_at,
            ttl_seconds=ttl_seconds,
            category=category,
            similarity=similarity,
            matched_query=matched_query,
            estimated_savings_usd=savings,
            model_inference_ms=round(infer_ms, 3) if infer_ms > 0 else None,
        )
        self._schedule_hit_telemetry(
            usage=hit_usage,
            attribution=attribution,
            event=CacheEventRecord(
                project_id=attribution.project_id,
                account_id=account_id,
                operation=UsageOperation.SEARCH.value,
                provider=sliced.provider,
                tier=tier,
                hit=True,
                category=category,
                lookup_ms=round(lookup_ms, 3),
                model_inference_ms=round(infer_ms, 3),
                estimated_savings_usd=savings,
                query_preview=request.query[:120],
                observed_at=now,
            ),
        )
        _annotate_root(current_observability(), request, stamped)
        return stamped

    # ------------------------------------------------------------- fetch flow

    async def execute_fetch(
        self,
        request: FetchRequest,
        *,
        policy: EffectiveCachePolicy,
        account_id: UUID,
        attribution: ExecutionAttribution,
        provider_key: str,
        upstream: Callable[[], Awaitable[FetchResponse]],
    ) -> FetchResponse:
        """Serve L3 canonical URL fetch cache or coalesce misses and write through."""

        now = self._clock()
        decision = evaluate_fetch_policy(
            request, policy=policy, account_id=account_id, project_id=attribution.project_id
        )
        if not decision.allow_read and not decision.allow_write:
            response = await upstream()
            if policy.cache_enabled:
                self._schedule_event(
                    CacheEventRecord(
                        project_id=attribution.project_id,
                        account_id=account_id,
                        operation=UsageOperation.FETCH.value,
                        provider=response.provider,
                        tier=CacheHitTier.BYPASS,
                        hit=False,
                        bypass_reason=decision.bypass_reason,
                        category=decision.category,
                        lookup_ms=0.0,
                        observed_at=now,
                    )
                )
            stamped = stamp_fetch_cache_info(
                response,
                cached=False,
                tier=CacheHitTier.BYPASS,
                now=now,
                category=decision.category,
                bypass_reason=decision.bypass_reason,
            )
            _annotate_root(current_observability(), request, stamped)
            return stamped

        canon_url = canonical_fetch_url(request)
        profile_hash = fetch_extraction_profile_hash(request, provider_key=provider_key)
        keys_by_scope = {
            scope: document_fetch_key(
                scope=scope, canonical_url=canon_url, extraction_profile_hash=profile_hash
            )
            for scope in decision.read_scopes
        }
        write_key = document_fetch_key(
            scope=decision.write_scope,
            canonical_url=canon_url,
            extraction_profile_hash=profile_hash,
        )

        if not decision.allow_read:
            u0 = time.perf_counter()
            raw_response = await upstream()
            upstream_ms = (time.perf_counter() - u0) * 1000.0
            await self._finalize_fetch_upstream(
                request=request,
                raw_response=raw_response,
                decision=decision,
                write_key=write_key,
                canonical_url=canon_url,
                profile_hash=profile_hash,
                account_id=account_id,
                attribution=attribution,
                now=now,
                lookup_ms=0.0,
                upstream_ms=upstream_ms,
            )
            stamped = stamp_fetch_cache_info(
                raw_response,
                cached=False,
                tier=CacheHitTier.BYPASS,
                now=now,
                ttl_seconds=decision.effective_ttl_seconds,
                category=decision.category,
                bypass_reason=decision.bypass_reason,
                etag=_extract_etag(raw_response),
            )
            _annotate_root(current_observability(), request, stamped)
            return stamped

        t0 = time.perf_counter()
        hit = await self._lookup_fetch(
            request=request,
            policy=policy,
            decision=decision,
            keys_by_scope=keys_by_scope,
            now=now,
            account_id=account_id,
            attribution=attribution,
        )
        lookup_ms = (time.perf_counter() - t0) * 1000.0
        if hit is not None:
            return hit

        flight_key = f"fetch:{attribution.project_id}:{write_key}:{request.max_chars or 'full'}"

        async def _run_flight() -> tuple[FetchResponse, bool]:
            u0 = time.perf_counter()
            raw = await upstream()
            upstream_ms = (time.perf_counter() - u0) * 1000.0
            cacheable = await self._finalize_fetch_upstream(
                request=request,
                raw_response=raw,
                decision=decision,
                write_key=write_key,
                canonical_url=canon_url,
                profile_hash=profile_hash,
                account_id=account_id,
                attribution=attribution,
                now=now,
                lookup_ms=lookup_ms,
                upstream_ms=upstream_ms,
            )
            return raw, cacheable

        (raw_response, cacheable), coalesced = await self._singleflight.do(flight_key, _run_flight)

        if coalesced and cacheable:
            return self._finish_fetch_hit(
                sliced=slice_fetch_response(raw_response, max_chars=request.max_chars),
                request=request,
                cached_at=now,
                ttl_seconds=decision.effective_ttl_seconds,
                category=decision.category,
                savings=_estimate_response_cost_usd(raw_response),
                etag=_extract_etag(raw_response),
                canonical_url=canon_url,
                now=now,
                lookup_ms=lookup_ms,
                account_id=account_id,
                attribution=attribution,
                coalesced=True,
            )

        stamped = stamp_fetch_cache_info(
            slice_fetch_response(raw_response, max_chars=request.max_chars)
            if coalesced
            else raw_response,
            cached=False,
            tier=CacheHitTier.MISS,
            now=now,
            ttl_seconds=decision.effective_ttl_seconds,
            category=decision.category,
            bypass_reason=decision.bypass_reason,
            etag=_extract_etag(raw_response),
        )
        _annotate_root(current_observability(), request, stamped)
        return stamped

    async def _finalize_fetch_upstream(
        self,
        *,
        request: FetchRequest,
        raw_response: FetchResponse,
        decision: CachePolicyDecision,
        write_key: str,
        canonical_url: str,
        profile_hash: str,
        account_id: UUID,
        attribution: ExecutionAttribution,
        now: datetime,
        lookup_ms: float,
        upstream_ms: float,
    ) -> bool:
        self._schedule_event(
            CacheEventRecord(
                project_id=attribution.project_id,
                account_id=account_id,
                operation=UsageOperation.FETCH.value,
                provider=raw_response.provider,
                tier=CacheHitTier.MISS if decision.allow_read else CacheHitTier.BYPASS,
                hit=False,
                bypass_reason=decision.bypass_reason,
                category=decision.category,
                lookup_ms=round(lookup_ms, 3),
                upstream_ms=round(upstream_ms, 3),
                query_preview=canonical_url[:120],
                observed_at=now,
            )
        )
        cacheable = decision.allow_write and is_cacheable_fetch_response(raw_response)
        if cacheable:
            await self._write_fetch_entry(
                request=request,
                response=raw_response,
                decision=decision,
                write_key=write_key,
                canonical_url=canonical_url,
                profile_hash=profile_hash,
                account_id=account_id,
                attribution=attribution,
                now=now,
            )
        return cacheable

    async def _lookup_fetch(
        self,
        *,
        request: FetchRequest,
        policy: EffectiveCachePolicy,
        decision: CachePolicyDecision,
        keys_by_scope: dict[str, str],
        now: datetime,
        account_id: UUID,
        attribution: ExecutionAttribution,
    ) -> FetchResponse | None:
        obs = current_observability()
        timeout_s = max(0.02, policy.lookup_timeout_ms / 1000.0)
        with obs.span(TraceSpanName.CACHE_LOOKUP, attributes={"polyweb.operation.name": "fetch"}):
            t0 = time.perf_counter()
            try:
                async with asyncio.timeout(timeout_s):
                    entry = await self._store.get_document(
                        scopes=decision.read_scopes,
                        cache_key_by_scope=keys_by_scope,
                        now=now,
                    )
                    if entry is None:
                        return None
                    if not _document_satisfies_request(entry, request, decision, now):
                        return None
                    lookup_ms = (time.perf_counter() - t0) * 1000.0
                    stored = FetchResponse.model_validate_json(entry.payload_json)
                    self._buffer_doc_touch(entry.cache_key, now)
                    return self._finish_fetch_hit(
                        sliced=slice_fetch_response(stored, max_chars=request.max_chars),
                        request=request,
                        cached_at=entry.created_at,
                        ttl_seconds=max(
                            0, int((entry.expires_at - entry.created_at).total_seconds())
                        ),
                        category=entry.category,
                        savings=entry.estimated_unit_cost_usd,
                        etag=entry.etag,
                        canonical_url=entry.canonical_url,
                        now=now,
                        lookup_ms=lookup_ms,
                        account_id=account_id,
                        attribution=attribution,
                    )
            except TimeoutError:
                logger.warning(
                    "fetch cache lookup timed out after %d ms; failing open",
                    policy.lookup_timeout_ms,
                )
            except Exception:
                logger.warning("fetch cache lookup failed; failing open", exc_info=True)
        return None

    def _finish_fetch_hit(
        self,
        *,
        sliced: FetchResponse,
        request: FetchRequest,
        cached_at: datetime,
        ttl_seconds: int,
        category: CacheVolatilityTier,
        savings: Decimal,
        etag: str | None,
        canonical_url: str,
        now: datetime,
        lookup_ms: float,
        account_id: UUID,
        attribution: ExecutionAttribution,
        coalesced: bool = False,
    ) -> FetchResponse:
        hit_usage = _build_hit_usage(
            provider=sliced.provider,
            operation=UsageOperation.FETCH,
            tier=CacheHitTier.URL,
            category=category,
            age_seconds=compute_age_seconds(cached_at, now),
            savings=savings,
            lookup_ms=lookup_ms,
            now=now,
            coalesced=coalesced,
        )
        stamped = stamp_fetch_cache_info(
            sliced.model_copy(update={"usage": hit_usage}),
            cached=True,
            tier=CacheHitTier.URL,
            now=now,
            cached_at=cached_at,
            ttl_seconds=ttl_seconds,
            category=category,
            estimated_savings_usd=savings,
            etag=etag,
        )
        self._schedule_hit_telemetry(
            usage=hit_usage,
            attribution=attribution,
            event=CacheEventRecord(
                project_id=attribution.project_id,
                account_id=account_id,
                operation=UsageOperation.FETCH.value,
                provider=sliced.provider,
                tier=CacheHitTier.URL,
                hit=True,
                category=category,
                lookup_ms=round(lookup_ms, 3),
                estimated_savings_usd=savings,
                query_preview=canonical_url[:120],
                observed_at=now,
            ),
        )
        _annotate_root(current_observability(), request, stamped)
        return stamped

    # -------------------------------------------- purge, sweep & background IO

    async def purge(
        self,
        *,
        project_id: UUID | None = None,
        account_id: UUID | None = None,
        category: CacheVolatilityTier | None = None,
        tier: str | None = None,
        url_prefix: str | None = None,
        include_pinned: bool = False,
        expired_only: bool = False,
        policy: EffectiveCachePolicy | None = None,
    ) -> CacheCleanupResult:
        """Purge cached entries matching scope/category/tier/url filters."""

        now = self._clock()
        removed_exact = 0
        freed_exact = 0
        exact_keys: list[str] = []
        removed_docs = 0
        freed_docs = 0
        if tier in (None, "search", "exact", "semantic"):
            removed_exact, freed_exact, exact_keys = await self._store.purge_exact(
                project_id=project_id,
                account_id=account_id,
                category=category,
                include_pinned=include_pinned,
                expired_only=expired_only,
                now=now,
            )
        if tier in (None, "fetch", "url"):
            removed_docs, freed_docs = await self._store.purge_documents(
                project_id=project_id,
                account_id=account_id,
                category=category,
                url_prefix=url_prefix,
                include_pinned=include_pinned,
                expired_only=expired_only,
                now=now,
            )
        vec_removed = 0
        if exact_keys and self._semantic is not None:
            with suppress(Exception):
                vec_removed = await self._semantic.delete_exact_keys(exact_keys, policy=policy)
        return CacheCleanupResult(
            purged_removed=removed_exact + removed_docs,
            vector_removed=vec_removed,
            freed_bytes=freed_exact + freed_docs,
            ran_at=now,
        )

    async def run_cleanup(
        self,
        *,
        policy: EffectiveCachePolicy,
        project_id: UUID | None = None,
        account_id: UUID | None = None,
    ) -> CacheCleanupResult:
        """Run one bounded expired + value-aware capacity eviction sweep."""

        now = self._clock()
        result, removed_keys = await self._store.sweep(
            now=now,
            max_cache_bytes=policy.max_cache_bytes,
            max_entries=policy.max_entries,
            project_id=project_id,
            account_id=account_id,
        )
        vec_removed = 0
        if removed_keys and self._semantic is not None:
            with suppress(Exception):
                vec_removed = await self._semantic.delete_exact_keys(removed_keys, policy=policy)
        if vec_removed:
            return result.model_copy(update={"vector_removed": vec_removed})
        return result

    async def flush_touches(self) -> None:
        """Flush buffered hit counts & access timestamps in one batch transaction."""

        exact_batch = [(k, ts, cnt) for k, (ts, cnt) in self._exact_touches.items()]
        doc_batch = [(k, ts, cnt) for k, (ts, cnt) in self._doc_touches.items()]
        self._exact_touches.clear()
        self._doc_touches.clear()
        self._last_touch_flush = time.monotonic()
        if exact_batch:
            with suppress(Exception):
                await self._store.touch_exact_batch(exact_batch)
        if doc_batch:
            with suppress(Exception):
                await self._store.touch_document_batch(doc_batch)

    def _buffer_exact_touch(self, key: str, now: datetime) -> None:
        prev = self._exact_touches.get(key)
        self._exact_touches[key] = (now, (prev[1] if prev else 0) + 1)
        self._maybe_schedule_touch_flush()

    def _buffer_doc_touch(self, key: str, now: datetime) -> None:
        prev = self._doc_touches.get(key)
        self._doc_touches[key] = (now, (prev[1] if prev else 0) + 1)
        self._maybe_schedule_touch_flush()

    def _maybe_schedule_touch_flush(self) -> None:
        if self._closed:
            return
        total = len(self._exact_touches) + len(self._doc_touches)
        elapsed = time.monotonic() - self._last_touch_flush
        if total >= _TOUCH_BATCH_MAX or elapsed >= _TOUCH_FLUSH_INTERVAL_SECONDS:
            self._spawn(self.flush_touches())

    def _schedule_event(self, event: CacheEventRecord) -> None:
        async def _write() -> None:
            try:
                await self._store.record_event(event)
            except Exception:
                logger.warning("cache.event_write_failed", exc_info=True)

        self._spawn(_write())

    def _schedule_hit_telemetry(
        self,
        *,
        usage: UsageEvent,
        attribution: ExecutionAttribution,
        event: CacheEventRecord,
    ) -> None:
        trace_id = current_observability().current_trace_id()

        async def _record() -> None:
            try:
                await self._store.record_event(event)
            except Exception:
                logger.warning("cache.hit_event_write_failed", exc_info=True)
            if self._repository is not None:
                try:
                    await self._repository.record_usage(
                        usage,
                        attribution=attribution,
                        trace_id=trace_id,
                        cost=UsageCost(usd=Decimal("0"), source=CostSource.ESTIMATED),
                    )
                except Exception:
                    logger.warning("cache.hit_usage_write_failed", exc_info=True)

        self._spawn(_record())

    async def _write_search_entry(
        self,
        *,
        request: SearchRequest,
        response: SearchResponse,
        policy: EffectiveCachePolicy,
        decision: CachePolicyDecision,
        write_key: str,
        norm_q: str,
        context_hash: str,
        account_id: UUID,
        attribution: ExecutionAttribution,
        now: datetime,
    ) -> bool:
        pub_dates = tuple(r.published_at for r in response.results if r.published_at is not None)
        domains = tuple(
            (urlsplit(str(r.url)).hostname or "").removeprefix("www.") for r in response.results
        )
        refined = classify_query_heuristic(
            request.query,
            policy=policy,
            tight_recency=decision.category is CacheVolatilityTier.REALTIME,
            published_dates=pub_dates,
            result_domains=domains,
            now=now,
        )
        ttl_s = refined.recommended_ttl_seconds
        if ttl_s <= 0:
            return False
        clean_payload = response.model_copy(update={"cache": None}).model_dump_json()
        entry = ExactCacheEntry(
            cache_key=write_key,
            scope=decision.write_scope,
            project_id=attribution.project_id,
            account_id=account_id,
            operation=UsageOperation.SEARCH.value,
            provider=response.provider,
            normalized_query=norm_q,
            raw_query=request.query,
            context_hash=context_hash,
            cached_limit=request.limit,
            payload_json=clean_payload,
            payload_bytes=len(clean_payload.encode("utf-8")),
            category=refined.category,
            sub_category=refined.sub_category,
            pinned=False,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl_s),
            last_accessed_at=now,
            hit_count=0,
            estimated_unit_cost_usd=_estimate_response_cost_usd(response),
        )
        try:
            async with asyncio.timeout(0.05):
                await self._store.put_exact(entry, replace=not decision.allow_read)
        except Exception:
            logger.warning("L1 search cache write-through failed; continuing", exc_info=True)
            return False

        if self._semantic is not None and refined.category is not CacheVolatilityTier.REALTIME:
            semantic = self._semantic

            async def _index() -> None:
                try:
                    await semantic.index_entry(entry=entry, policy=policy, response=response)
                except Exception:
                    logger.warning("L2 semantic indexing failed; ignoring", exc_info=True)

            self._spawn(_index())
        return True

    async def _write_fetch_entry(
        self,
        *,
        request: FetchRequest,
        response: FetchResponse,
        decision: CachePolicyDecision,
        write_key: str,
        canonical_url: str,
        profile_hash: str,
        account_id: UUID,
        attribution: ExecutionAttribution,
        now: datetime,
    ) -> None:
        ttl_s = decision.effective_ttl_seconds
        if ttl_s <= 0:
            return
        clean_payload = response.model_copy(update={"cache": None}).model_dump_json()
        entry = DocumentCacheEntry(
            cache_key=write_key,
            scope=decision.write_scope,
            project_id=attribution.project_id,
            account_id=account_id,
            provider=response.provider,
            canonical_url=canonical_url,
            extraction_profile_hash=profile_hash,
            max_chars=request.max_chars,
            payload_json=clean_payload,
            payload_bytes=len(clean_payload.encode("utf-8")),
            etag=_extract_etag(response),
            category=decision.category,
            pinned=False,
            created_at=now,
            expires_at=now + timedelta(seconds=ttl_s),
            last_accessed_at=now,
            hit_count=0,
            estimated_unit_cost_usd=_estimate_response_cost_usd(response),
        )
        try:
            async with asyncio.timeout(0.05):
                await self._store.put_document(entry)
        except Exception:
            logger.warning("L3 fetch cache write-through failed; continuing", exc_info=True)

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        if self._closed:
            coro.close()
            return
        task: asyncio.Task[Any] = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)


def _build_hit_usage(
    *,
    provider: str,
    operation: UsageOperation,
    tier: CacheHitTier,
    category: CacheVolatilityTier,
    age_seconds: int,
    savings: Decimal,
    lookup_ms: float,
    now: datetime,
    coalesced: bool = False,
) -> UsageEvent:
    metadata: dict[str, Any] = {
        "cached": True,
        "cache_hit_tier": tier.value,
        "cache_age_seconds": age_seconds,
        "cache_category": category.value,
        "estimated_savings_usd": str(savings),
    }
    if coalesced:
        metadata["coalesced"] = True
    return UsageEvent(
        provider=provider,
        operation=operation,
        units=Decimal("0"),
        unit_kind=UnitKind.FREE,
        display_unit="free",
        observed_at=now,
        latency_ms=round(lookup_ms),
        status=UsageStatus.SUCCESS,
        metadata=metadata,
    )


def _estimate_response_cost_usd(response: SearchResponse | FetchResponse) -> Decimal:
    if response.usage is None:
        return Decimal("0")
    priced = usage_cost(response.usage, auth_mode=AuthMode.KEYED)
    return priced.usd if priced is not None else Decimal("0")


def _extract_etag(response: FetchResponse) -> str | None:
    meta = response.document.metadata
    val = meta.get("etag") or meta.get("ETag")
    return str(val) if isinstance(val, str) and val else None


def _etag_mismatch(request: FetchRequest, cached_etag: str | None) -> bool:
    opts = request.provider_options
    if opts is None or opts.tinyfish is None:
        return False
    requested = opts.tinyfish.if_none_match
    if not requested:
        return False
    return cached_etag is None or requested != cached_etag


def _document_satisfies_request(
    entry: DocumentCacheEntry,
    request: FetchRequest,
    decision: CachePolicyDecision,
    now: datetime,
) -> bool:
    if entry.max_chars is not None and (
        request.max_chars is None or request.max_chars > entry.max_chars
    ):
        return False
    max_age = decision.caller_max_age_seconds
    if max_age is not None and compute_age_seconds(entry.created_at, now) > max_age:
        return False
    return not _etag_mismatch(request, entry.etag)


__all__ = [
    "CacheService",
    "SemanticEngineHook",
    "SemanticLookupOutcome",
]
