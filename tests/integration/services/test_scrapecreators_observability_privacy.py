"""Integration tests for ScrapeCreators Delivery 11 (POLYWEBMCP-167).

Verifies with synthetic sentinel values and fixed clocks:
1. Trace privacy at capture, export (including multi-batch/cross-process flush
   order), persisted SQLite rows, trace read API, replay store, forwarded MCP
   metadata-only propagation, and cache entry/metrics redaction.
2. Usage & cache analytics: confirmed 0 credits vs unknown/pending metering,
   retry accounting without duplicate cost attribution, local vs upstream cache
   savings partition, and zero double-counting of upstream-cached calls.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import text

from polyweb.infrastructure.observability import (
    NO_OP_OBSERVABILITY,
    _payload_capture_allowed,
    bind_trace_capture,
    suppress_payload_capture,
    use_observability,
)
from polyweb.infrastructure.observability_asgi import (
    METADATA_ONLY_HEADER,
    _ResponseRecorder,
)
from polyweb.models.cache import (
    CacheEventRecord,
    CacheHitTier,
    CacheOrigin,
    CacheVolatilityTier,
    DocumentCacheEntry,
)
from polyweb.models.contracts import (
    FetchedDocument,
    FetchResponse,
    SearchRequest,
    SearchResponse,
    SearchResult,
    UnitKind,
    UsageCost,
    UsageEvent,
    UsageOperation,
    UsageStatus,
)
from polyweb.models.observability import (
    ActorType,
    ExecutionAttribution,
    TraceAttribute,
    TraceEventDetail,
    TraceOperation,
    TraceOutcome,
    TraceSpanKind,
    TraceSpanRecord,
    TraceStatusCode,
)
from polyweb.models.projects import ProjectCreate, ProjectTracePolicy, TraceDetailPolicy
from polyweb.models.settlement import SettlementState
from polyweb.models.usage import UsageWindow
from polyweb.persistence.cache.sqlite_store import SQLiteCacheStore
from polyweb.persistence.otel_exporter import (
    _record_rows,
    _write_rows_and_scrub,
    write_trace_spans,
)
from polyweb.persistence.settlement import DispatchSettlementRow
from polyweb.persistence.storage import SQLiteRepository
from polyweb.persistence.timestamps import stored_timestamp
from polyweb.services.monitoring import collect_project_usage
from polyweb.services.projects import ProjectService
from polyweb.services.result_replay import ResultReplayStore
from tests.fixtures.auth import TEMP_PASSWORD, create_temp_user, temp_email, temp_principal

NOW = datetime(2026, 12, 23, 14, 0, 0, tzinfo=UTC)
PROJECT_ID = UUID("11111111-2222-4333-8444-555555555555")
OWNER_ID = UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")

QUERY_SENTINEL = "sc_secret_query_sentinel_9911"
URL_SENTINEL = "https://www.instagram.com/p/SC_URL_SENTINEL_8822/?token=sc_secret_param"
RESPONSE_SENTINEL = "SC_RESPONSE_BODY_SENTINEL_7733"
KEY_SENTINEL = "sc_live_secret_key_sentinel_6644"
BALANCE_SENTINEL = "987654321"
CURSOR_SENTINEL = "cur_secret_cursor_sentinel_5555"
DIAG_SENTINEL = "vendor_raw_diag_sentinel_4466"

ALL_SENTINELS = (
    QUERY_SENTINEL,
    URL_SENTINEL,
    RESPONSE_SENTINEL,
    KEY_SENTINEL,
    BALANCE_SENTINEL,
    CURSOR_SENTINEL,
    DIAG_SENTINEL,
)


class _StubSpanHandle:
    """Minimal SpanHandle double for testing _ResponseRecorder header emission."""

    def __init__(self, trace_id: str, span_id: str) -> None:
        self.trace_id = trace_id
        self.span_id = span_id

    def set_attribute(self, key: str, value: object) -> None:
        del key, value

    def set_attributes(self, attributes: dict[str, object]) -> None:
        del attributes

    def add_event(self, name: str, attributes: dict[str, object] | None = None) -> None:
        del name, attributes

    def record_error(
        self, error_type: str, message: str, *, exception: BaseException | None = None
    ) -> None:
        del error_type, message, exception

    def set_outcome(self, outcome: str) -> None:
        del outcome


@pytest_asyncio.fixture
async def db_and_repo(tmp_path: Path) -> AsyncIterator[tuple[Path, SQLiteRepository]]:
    db_path = tmp_path / "sc11.db"
    store = await SQLiteRepository.open(db_path)
    yield db_path, store
    await store.close()


@pytest.mark.asyncio
async def test_scrapecreators_cross_batch_trace_suppression_zero_sentinel_leak(
    db_and_repo: tuple[Path, SQLiteRepository],
) -> None:
    """Out-of-order multi-batch OTel flushes (e.g. forwarded MCP) scrub every sentinel."""
    db_path, repo = db_and_repo
    trace_id = "ab" * 16
    root_span = TraceSpanRecord(
        project_id=PROJECT_ID,
        actor_type=ActorType.HUMAN,
        actor_id=OWNER_ID,
        user_id=str(OWNER_ID),
        span_id="1111111111111111",
        trace_id=trace_id,
        name="mcp search",
        kind=TraceSpanKind.SERVER,
        started_at=NOW,
        ended_at=NOW + timedelta(milliseconds=250),
        duration_ms=250,
        status_code=TraceStatusCode.OK,
        outcome=TraceOutcome.SUCCESS,
        operation=TraceOperation.SEARCH,
        provider=None,
        input_text=QUERY_SENTINEL,
        output_json=json.dumps(
            {
                "kind": "search_results",
                "query": QUERY_SENTINEL,
                "results": [{"title": RESPONSE_SENTINEL, "url": URL_SENTINEL, "snippet": ""}],
            }
        ),
        result_count=1,
        attributes={
            TraceAttribute.REQUEST_QUERY: QUERY_SENTINEL,
            TraceAttribute.REQUEST_URL: URL_SENTINEL,
            TraceAttribute.REQUEST_OPTIONS: json.dumps(
                {"cursor": CURSOR_SENTINEL, "provider_options": {"cursor": CURSOR_SENTINEL}}
            ),
            TraceAttribute.RESPONSE_OUTPUT_JSON: RESPONSE_SENTINEL,
            TraceAttribute.NATIVE_UNITS: "1",
            TraceAttribute.UNIT_KIND: "CREDIT",
            TraceAttribute.COST_ESTIMATED: True,
            TraceAttribute.RETRY_COUNT: 1,
        },
        events=[
            TraceEventDetail(
                name="provider.request",
                timestamp=NOW,
                attributes={
                    "query": QUERY_SENTINEL,
                    "cursor": CURSOR_SENTINEL,
                    "api_key": KEY_SENTINEL,
                    "creditCount": BALANCE_SENTINEL,
                },
            )
        ],
    )
    child_span = TraceSpanRecord(
        project_id=PROJECT_ID,
        actor_type=ActorType.HUMAN,
        actor_id=OWNER_ID,
        span_id="2222222222222222",
        parent_span_id="1111111111111111",
        trace_id=trace_id,
        name="polyweb.provider",
        kind=TraceSpanKind.CLIENT,
        started_at=NOW + timedelta(milliseconds=10),
        ended_at=NOW + timedelta(milliseconds=210),
        duration_ms=200,
        status_code=TraceStatusCode.ERROR,
        status_message=f"failed: {DIAG_SENTINEL} {KEY_SENTINEL}",
        outcome=TraceOutcome.ERROR,
        error_type="http_error",
        provider="scrapecreators",
        attributes={
            TraceAttribute.CAPTURE_PAYLOAD: False,
            TraceAttribute.PROVIDER: "scrapecreators",
            TraceAttribute.ERROR_REASON: f"{DIAG_SENTINEL} balance={BALANCE_SENTINEL}",
        },
        events=[
            TraceEventDetail(
                name="provider.response",
                timestamp=NOW + timedelta(milliseconds=210),
                attributes={
                    "content_preview": RESPONSE_SENTINEL,
                    "url": URL_SENTINEL,
                    "creditCount": BALANCE_SENTINEL,
                },
            )
        ],
    )

    # Flush batch 1 (root without provider yet), then batch 2 (child with scrapecreators).
    with closing(sqlite3.connect(db_path)) as conn:
        _write_rows_and_scrub(conn, _record_rows([root_span]), frozenset())
        conn.commit()
        _write_rows_and_scrub(conn, _record_rows([child_span]), frozenset({trace_id}))
        conn.commit()

    async with repo._session_factory() as session:
        raw_rows = (
            await session.execute(
                text(
                    "SELECT input_text, output_json, status_message, attributes_json, events_json "
                    "FROM trace_spans WHERE trace_id = :tid"
                ),
                {"tid": trace_id},
            )
        ).fetchall()
    raw_dump = json.dumps([tuple(row) for row in raw_rows], default=str)
    for sentinel in ALL_SENTINELS:
        assert sentinel not in raw_dump

    summaries = await repo.list_project_trace_summaries(project_id=PROJECT_ID)
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary.native_units == "1"
    assert summary.unit_kind == UnitKind.CREDIT
    assert summary.cost_estimated is True
    assert summary.retry_count == 1
    detail = await repo.get_project_trace(trace_id, project_id=PROJECT_ID)
    assert detail is not None
    assert detail.input is None
    assert detail.output is None
    assert detail.request_options is None
    assert detail.provider_options is None
    api_dump = json.dumps(
        [summary.model_dump(mode="json"), detail.model_dump(mode="json")],
        default=str,
    )
    for sentinel in ALL_SENTINELS:
        assert sentinel not in api_dump


@pytest.mark.asyncio
async def test_forwarded_metadata_only_header_and_replay_suppression() -> None:
    """Forwarded ASGI recorder emits metadata-only header and replay rejects suppressed calls."""
    seen_headers: list[tuple[bytes, bytes]] = []

    async def capture_send(msg: dict) -> None:
        if msg.get("type") == "http.response.start":
            seen_headers.extend(msg.get("headers") or [])

    root = _StubSpanHandle(trace_id="ab" * 16, span_id="11" * 8)
    recorder = _ResponseRecorder(NO_OP_OBSERVABILITY, root, forwarded=True)  # type: ignore[arg-type]
    wrapped_send = recorder.wrap(capture_send)
    with use_observability(NO_OP_OBSERVABILITY):
        bind_trace_capture(ProjectTracePolicy(detail=TraceDetailPolicy.FULL))
        suppress_payload_capture()
        assert not _payload_capture_allowed()
        await wrapped_send({"type": "http.response.start", "status": 200, "headers": []})
        await wrapped_send({"type": "http.response.body", "body": b"{}", "more_body": False})
    await recorder.finish()

    header_map = {k.lower(): v for k, v in seen_headers}
    assert header_map.get(METADATA_ONLY_HEADER.encode("latin-1")) == b"1"

    replay = ResultReplayStore()
    req = SearchRequest(project_id=str(PROJECT_ID), query=QUERY_SENTINEL)
    resp = SearchResponse(
        query=QUERY_SENTINEL,
        provider="scrapecreators",
        results=[
            SearchResult(title=RESPONSE_SENTINEL, url=URL_SENTINEL, snippet=RESPONSE_SENTINEL)
        ],
        total_results=1,
    )
    req_id = "ab" * 16
    assert not replay.record_eligible(req, resp, PROJECT_ID, capture=False, fallback_id=req_id)
    assert not replay.record_eligible(req, resp, PROJECT_ID, capture=True, fallback_id=req_id)
    assert replay.get(PROJECT_ID, req_id) is None


@pytest.mark.asyncio
async def test_scrapecreators_cache_admin_redaction_and_local_vs_upstream_metrics(
    tmp_path: Path,
) -> None:
    """Cache entries & hot_queries redact ScrapeCreators labels and partition local vs upstream."""
    store = SQLiteCacheStore(tmp_path / "cache.db")
    scope = f"project:{PROJECT_ID}"
    try:
        fetch_resp = FetchResponse(
            provider="scrapecreators",
            document=FetchedDocument(
                url=URL_SENTINEL,
                content=RESPONSE_SENTINEL,
                title="Private Creator Post",
                fetched_at=NOW,
            ),
        )
        payload = fetch_resp.model_dump_json()
        entry = DocumentCacheEntry(
            cache_key="a" * 64,
            scope=scope,
            project_id=PROJECT_ID,
            account_id=OWNER_ID,
            canonical_url=URL_SENTINEL,
            extraction_profile_hash="e" * 16,
            provider="scrapecreators",
            payload_json=payload,
            payload_bytes=len(payload.encode("utf-8")),
            category=CacheVolatilityTier.SEMI_STATIC,
            origin=CacheOrigin.LOCAL,
            created_at=NOW,
            expires_at=NOW + timedelta(hours=1),
            last_accessed_at=NOW,
        )
        assert await store.put_document(entry) is True
        await store.record_events_batch(
            [
                CacheEventRecord(
                    project_id=PROJECT_ID,
                    account_id=OWNER_ID,
                    operation="fetch",
                    provider="scrapecreators",
                    tier=CacheHitTier.URL,
                    hit=True,
                    origin=CacheOrigin.LOCAL,
                    category=CacheVolatilityTier.SEMI_STATIC,
                    lookup_ms=4.0,
                    estimated_savings_usd=Decimal("0.00188"),
                    query_preview=URL_SENTINEL,
                    observed_at=NOW,
                ),
                CacheEventRecord(
                    project_id=PROJECT_ID,
                    account_id=OWNER_ID,
                    operation="fetch",
                    provider="scrapecreators",
                    tier=CacheHitTier.UPSTREAM,
                    hit=True,
                    origin=CacheOrigin.UPSTREAM,
                    category=CacheVolatilityTier.SEMI_STATIC,
                    lookup_ms=2.0,
                    upstream_ms=108.0,
                    estimated_savings_usd=Decimal("0.01880"),
                    query_preview=URL_SENTINEL,
                    observed_at=NOW + timedelta(seconds=10),
                ),
            ]
        )

        items, total = await store.list_entries(scope=scope, now=NOW + timedelta(seconds=20))
        assert total == 1
        assert URL_SENTINEL not in items[0].label
        assert "SC_URL_SENTINEL" not in items[0].label
        assert items[0].origin == CacheOrigin.LOCAL

        probed_items, probed_total = await store.list_entries(
            scope=scope,
            query_filter="SC_URL_SENTINEL",
            now=NOW + timedelta(seconds=20),
        )
        assert probed_total == 0 and probed_items == []

        metrics = await store.get_metrics_snapshot(
            scope=scope,
            window_seconds=86400,
            now=NOW + timedelta(seconds=30),
        )
        assert metrics.total_hits == 2
        assert metrics.local_hits == 1
        assert metrics.upstream_hits == 1
        assert metrics.hits_by_tier["url"] == 1
        assert metrics.hits_by_tier["upstream"] == 1
        assert metrics.local_savings_usd == Decimal("0.00188")
        assert metrics.upstream_savings_usd == Decimal("0.01880")
        assert metrics.estimated_savings_usd == Decimal("0.02068")
        assert metrics.avg_local_hit_latency_ms == pytest.approx(4.0)
        assert metrics.avg_upstream_hit_latency_ms == pytest.approx(110.0)
        for hot in metrics.hot_queries:
            assert URL_SENTINEL not in hot.query
    finally:
        await store.aclose()


@pytest.mark.asyncio
async def test_usage_analytics_zero_vs_unknown_retries_upstream_cache_no_duplicate_cost(
    db_and_repo: tuple[Path, SQLiteRepository],
) -> None:
    """Shared usage window cleanly separates 0 vs unknown, retries, upstream cache, and holds."""
    db_path, repo = db_and_repo
    user = await create_temp_user(
        repo, email=temp_email("sc11"), password=TEMP_PASSWORD, system_admin=True
    )
    actor = temp_principal(user)
    project = await ProjectService(repo).create_project(actor, ProjectCreate(name="SC11 Usage"))
    attribution = ExecutionAttribution(
        project_id=project.id,
        actor_type=ActorType.HUMAN,
        actor_id=user.id,
    )

    await repo.record_usage(
        UsageEvent(
            provider="scrapecreators",
            operation=UsageOperation.FETCH,
            units=Decimal("0"),
            unit_kind=UnitKind.CREDIT,
            observed_at=NOW - timedelta(hours=4),
            request_id="req-zero",
            metadata={"route_id": "instagram.comments"},
            latency_ms=140,
            status=UsageStatus.SUCCESS,
        ),
        attribution=attribution,
        cost=UsageCost(usd=Decimal("0"), source="reported"),
    )
    await repo.record_usage(
        UsageEvent(
            provider="scrapecreators",
            operation=UsageOperation.FETCH,
            units=Decimal("0"),
            unit_kind=UnitKind.CREDIT,
            observed_at=NOW - timedelta(hours=3),
            request_id="req-upstream-cache",
            metadata={"upstream_cached": True, "route_id": "instagram.post"},
            latency_ms=95,
            status=UsageStatus.SUCCESS,
        ),
        attribution=attribution,
        cost=UsageCost(usd=Decimal("0"), source="reported"),
    )
    await repo.record_usage(
        UsageEvent(
            provider="scrapecreators",
            operation=UsageOperation.SEARCH,
            units=Decimal("25"),
            unit_kind=UnitKind.CREDIT,
            observed_at=NOW - timedelta(hours=2),
            request_id="req-pending",
            metadata={"pending_settlement": True, "route_id": "google.search.company_ads"},
            latency_ms=420,
            status=UsageStatus.SUCCESS,
        ),
        attribution=attribution,
        cost=UsageCost(usd=Decimal("0.047"), source="estimated"),
    )
    pending_ts = stored_timestamp(NOW - timedelta(hours=2))
    async with repo._session_factory() as session:
        session.add(
            DispatchSettlementRow(
                attempt_id="att-pending-1",
                provider="scrapecreators",
                operation=UsageOperation.SEARCH.value,
                auth_mode="keyed",
                route_id="google.search.company_ads",
                project_id=str(project.id),
                state=SettlementState.RESERVED.value,
                reserved_native_text="25",
                reserved_crd_text="0",
                reserved_micros=47_000,
                sync_generation=0,
                overcharge_detected=0,
                created_at=pending_ts,
                updated_at=pending_ts,
            )
        )
        await session.commit()
    # 4) Failed 503 attempt followed by succeeded 15-credit retry on the same trace_id.
    retry_tid = "cd" * 16
    await repo.record_usage(
        UsageEvent(
            provider="scrapecreators",
            operation=UsageOperation.FETCH,
            units=Decimal("0"),
            unit_kind=UnitKind.CREDIT,
            observed_at=NOW - timedelta(hours=1, seconds=5),
            request_id="req-retried",
            metadata={"route_id": "instagram.comments"},
            latency_ms=80,
            status=UsageStatus.FAILURE,
        ),
        attribution=attribution,
        trace_id=retry_tid,
    )
    await repo.record_usage(
        UsageEvent(
            provider="scrapecreators",
            operation=UsageOperation.FETCH,
            units=Decimal("15"),
            unit_kind=UnitKind.CREDIT,
            observed_at=NOW - timedelta(hours=1),
            request_id="req-retried",
            metadata={"route_id": "instagram.comments"},
            latency_ms=310,
            status=UsageStatus.SUCCESS,
        ),
        attribution=attribution,
        trace_id=retry_tid,
        cost=UsageCost(usd=Decimal("0.0282"), source="estimated"),
    )
    write_trace_spans(
        db_path,
        [
            TraceSpanRecord(
                project_id=project.id,
                actor_type=ActorType.HUMAN,
                actor_id=user.id,
                user_id=str(user.id),
                span_id="3333333333333333",
                trace_id="cd" * 16,
                name="POST /fetch",
                kind=TraceSpanKind.SERVER,
                started_at=NOW - timedelta(hours=1),
                ended_at=NOW - timedelta(hours=1) + timedelta(milliseconds=310),
                duration_ms=310,
                status_code=TraceStatusCode.OK,
                outcome=TraceOutcome.SUCCESS,
                operation=TraceOperation.FETCH,
                provider="scrapecreators",
                attributes={
                    TraceAttribute.CAPTURE_PAYLOAD: False,
                    TraceAttribute.RETRY_COUNT: 1,
                },
            )
        ],
    )

    usage = await collect_project_usage(
        repo,
        actor,
        project.id,
        window=UsageWindow.D7,
        now=NOW,
    )
    assert usage.summary.total_calls == 3
    assert usage.summary.total_provider_credits == Decimal("15")
    assert usage.summary.total_cost_usd == Decimal("0.0282")
    assert usage.summary.zero_credit_calls == 1
    assert usage.summary.unknown_credit_calls == 1
    assert usage.summary.retry_count == 1
    assert usage.summary.pending_metering.count == 1
    assert usage.summary.pending_metering.reserved_credits == Decimal("25")
    assert usage.summary.pending_metering.reserved_cost_usd == Decimal("0.047")
