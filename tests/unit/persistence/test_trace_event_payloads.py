import json
from datetime import UTC, datetime

import pytest
from pydantic import AnyHttpUrl

from polyweb.models.contracts import FetchedDocument, FetchResponse
from polyweb.models.observability import (
    TraceAttribute,
    TraceEventDetail,
    TraceSpanKind,
    TraceSpanRecord,
)
from polyweb.models.projects import ProjectTracePolicy, TraceDetailPolicy
from polyweb.persistence.storage import _trace_cache_fields, _trace_events
from polyweb.persistence.trace_policy import apply_trace_policy
from polyweb.services.execution import _provider_response_event


@pytest.mark.parametrize(
    "raw, expected",
    [
        ('[{"title":"one"}]', [{"title": "one"}]),
        ('{"count":1}', {"count": 1}),
        ("[{broken", "[{broken"),
    ],
)
def test_stored_provider_results_are_decoded_safely(raw: str, expected: object) -> None:
    events = _trace_events(
        json.dumps(
            [
                {
                    "name": "polyweb.provider.response",
                    "timestamp": "2026-01-01T00:00:00Z",
                    "attributes": {"results": raw},
                }
            ]
        )
    )
    assert events[0].attributes["results"] == expected


@pytest.mark.parametrize("size", [3, 1000, 1001])
def test_fetch_preview_is_bounded_and_redacted(size: int) -> None:
    now = datetime.now(UTC)
    response = FetchResponse(
        provider="example",
        document=FetchedDocument(
            url=AnyHttpUrl("https://example.com"), content="x" * size, fetched_at=now
        ),
    )
    attributes = _provider_response_event(response)
    assert attributes["content_preview"] == "x" * min(size, 1000)
    assert attributes["content_truncated"] is (size > 1000)
    record = TraceSpanRecord(
        span_id="1",
        trace_id="1",
        name="provider",
        kind=TraceSpanKind.INTERNAL,
        started_at=now,
        ended_at=now,
        duration_ms=0,
        events=[
            TraceEventDetail(name="polyweb.provider.response", timestamp=now, attributes=attributes)
        ],
    )
    stripped = apply_trace_policy(record, ProjectTracePolicy(detail=TraceDetailPolicy.METADATA))
    assert "content_preview" not in stripped.events[0].attributes
    assert "content_truncated" not in stripped.events[0].attributes
    assert stripped.events[0].attributes["content_length"] == size


def test_negative_span_duration_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    from polyweb.persistence.otel_exporter import _duration_ms

    with caplog.at_level("WARNING"):
        assert _duration_ms(2_000_000, 1_000_000) == 0
    assert "ended before its start" in caplog.text


def test_trace_cache_fields_projects_bypass_mode_ttl_provider_and_similarity() -> None:
    ta = TraceAttribute
    valid = _trace_cache_fields(
        json.dumps(
            {
                ta.CACHE_HIT_TIER: "semantic",
                ta.CACHE_BYPASS_REASON: "pii:email",
                ta.CACHE_MODE: "cached",
                ta.CACHE_TTL_REMAINING_SECONDS: 285,
                ta.CACHE_SOURCE_PROVIDER: "brave",
                ta.CACHE_SIMILARITY: 0.94,
            }
        )
    )
    assert valid.cache_bypass_reason == "pii:email"
    assert valid.cache_mode == "cached"
    assert valid.cache_ttl_remaining_seconds == 285
    assert valid.cache_source_provider == "brave"
    assert valid.cache_similarity == 0.94

    invalid = _trace_cache_fields(
        json.dumps(
            {
                ta.CACHE_BYPASS_REASON: "jane.doe@example.org",
                ta.CACHE_MODE: "bogus",
                ta.CACHE_TTL_REMAINING_SECONDS: -1,
                ta.CACHE_SOURCE_PROVIDER: "https://evil.invalid/x",
                ta.CACHE_SIMILARITY: 1.5,
            }
        )
    )
    assert (
        invalid.cache_bypass_reason,
        invalid.cache_mode,
        invalid.cache_ttl_remaining_seconds,
        invalid.cache_source_provider,
        invalid.cache_similarity,
    ) == (None, None, None, None, None)
