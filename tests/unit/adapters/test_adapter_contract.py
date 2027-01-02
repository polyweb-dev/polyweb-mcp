from types import SimpleNamespace
from typing import Any
from uuid import UUID

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from pydantic import SecretStr

from polyweb.adapters import (
    brave,
    exa,
    firecrawl,
    keenable,
    parallel,
    scrapecreators,
    serper,
    tavily,
    tinyfish,
    youcom,
)
from polyweb.infrastructure.observability import OtelObservability, use_observability
from polyweb.infrastructure.resilience import ProviderOperationError, ResilientRunner
from polyweb.models.contracts import FetchRequest, SearchRequest, UsageOperation
from polyweb.models.observability import TraceSpanName
from polyweb.models.provider_options import BraveSearchOptions, SearchProviderOptions

_PID, _SECRET, _URL = (
    UUID("00000000-0000-4000-8000-0000000000aa"),
    "sk-test-secret-99",
    "https://example.com/document",
)
_OK: dict[tuple[str, str], Any] = {
    ("brave", "search"): {"web": {"results": [{"title": "B", "url": _URL, "description": "d"}]}},
    ("keenable", "search"): {"results": [{"title": "K", "url": _URL, "snippet": "s"}]},
    ("keenable", "fetch"): {"url": _URL, "title": "K", "content": "keenable body"},
    ("parallel", "search"): {
        "search_id": "s1",
        "results": [{"title": "P", "url": _URL, "excerpts": ["e"]}],
    },
    ("parallel", "fetch"): {
        "extract_id": "e1",
        "results": [{"url": _URL, "title": "P", "full_content": "p body"}],
    },
    ("scrapecreators", "search"): {
        "success": True,
        "credits_charged": 1,
        "credits_remaining": 100,
        "results": [{"title": "SC", "url": _URL, "description": "s"}],
    },
    ("scrapecreators", "fetch"): {
        "success": True,
        "credits_charged": 1,
        "credits_remaining": 100,
        "legacy": {"name": "Example", "screen_name": "example", "description": "sc body"},
    },
    ("serper", "search"): {"organic": [{"title": "S", "link": _URL, "snippet": "s"}]},
    ("serper", "fetch"): {"text": "serper body", "metadata": {"title": "S"}},
    ("tinyfish", "search"): {"results": [{"title": "T", "url": _URL, "snippet": "s"}]},
    ("tinyfish", "fetch"): {"results": [{"url": _URL, "title": "T", "content": "t body"}]},
    ("you", "search"): {"results": {"web": [{"title": "Y", "url": _URL, "snippets": ["s"]}]}},
    ("you", "fetch"): [{"url": _URL, "title": "Y", "markdown": "you body"}],
}
_HTTP_CLS: dict[str, Any] = {
    "brave": brave.BraveAdapter,
    "keenable": keenable.KeenableAdapter,
    "parallel": parallel.ParallelAdapter,
    "scrapecreators": scrapecreators.ScrapeCreatorsAdapter,
    "serper": serper.SerperAdapter,
    "tinyfish": tinyfish.TinyfishAdapter,
    "you": youcom.YoucomAdapter,
}


async def test_fake_adapter_implements_shared_contract(fake_adapter) -> None:
    search_request = SearchRequest(
        project_id="00000000-0000-4000-8000-0000000000aa", query="contract test"
    )
    search_response = await fake_adapter.search(search_request)
    assert search_response.provider == fake_adapter.name
    assert str(search_response.results[0].url) == "https://example.com/result"
    assert search_response.usage is not None
    assert search_response.usage.operation is UsageOperation.SEARCH

    fetch_request = FetchRequest(
        project_id="00000000-0000-4000-8000-0000000000aa", url="https://example.com/document"
    )
    fetch_response = await fake_adapter.fetch(fetch_request)
    assert fetch_response.provider == fake_adapter.name
    assert fetch_response.document.url == fetch_request.url

    estimate = await fake_adapter.estimate_cost(search_request)
    assert estimate.provider == fake_adapter.name
    assert estimate.operation is UsageOperation.SEARCH

    health = await fake_adapter.health()
    assert health.provider == fake_adapter.name
    assert await fake_adapter.quota() is None


def _build_adapter(provider: str, op: str, mode: str) -> tuple[Any, httpx.AsyncClient]:
    key = SecretStr(_SECRET)

    def _h(_: httpx.Request) -> httpx.Response:
        if mode == "http_error":
            return httpx.Response(502, json={"error": "down"})
        return (
            httpx.Response(200, content=b"{bad")
            if mode == "bad_payload"
            else httpx.Response(200, json=_OK[(provider, op)])
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(_h))
    runner = ResilientRunner(client, max_attempts=1)
    if provider in _HTTP_CLS:
        return _HTTP_CLS[provider](client, runner=runner, api_key=key), client

    async def _sdk(*_a: Any, **_kw: Any) -> Any:
        if mode == "http_error":
            raise RuntimeError("502 bad gateway")
        if provider == "exa":
            if mode == "bad_payload":
                return SimpleNamespace(results="bad")
            it = SimpleNamespace(
                url=_URL,
                title="E",
                text="exa body",
                highlights=["h"],
                summary=None,
                score=0.9,
                published_date=None,
            )
            return SimpleNamespace(results=[it], cost_dollars=None, request_id="r1")
        if provider == "firecrawl":
            if mode == "bad_payload":
                return {"success": False}
            return (
                {"data": [{"title": "F", "url": _URL, "description": "d"}]}
                if op == "search"
                else {"data": {"markdown": "fc body", "metadata": {"title": "F"}}}
            )
        if mode == "bad_payload":
            return {"results": "bad"} if op == "search" else {"results": []}
        return (
            {"results": [{"title": "Tv", "url": _URL, "content": "s", "score": 0.8}]}
            if op == "search"
            else {"results": [{"url": _URL, "raw_content": "tv body"}]}
        )

    sdk: Any = SimpleNamespace(search=_sdk, get_contents=_sdk, scrape=_sdk, extract=_sdk)
    cls = {
        "exa": exa.ExaAdapter,
        "firecrawl": firecrawl.FirecrawlAdapter,
        "tavily": tavily.TavilyAdapter,
    }[provider]
    return cls(client, runner=runner, sdk_client=sdk, api_key=key), client


@pytest.mark.parametrize(
    ("provider", "op"),
    [
        ("brave", "search"),
        ("exa", "search"),
        ("exa", "fetch"),
        ("firecrawl", "search"),
        ("firecrawl", "fetch"),
        ("keenable", "search"),
        ("keenable", "fetch"),
        ("parallel", "search"),
        ("parallel", "fetch"),
        ("scrapecreators", "search"),
        ("scrapecreators", "fetch"),
        ("serper", "search"),
        ("serper", "fetch"),
        ("tavily", "search"),
        ("tavily", "fetch"),
        ("tinyfish", "search"),
        ("tinyfish", "fetch"),
        ("you", "search"),
        ("you", "fetch"),
    ],
)
async def test_all_adapters_emit_provider_http_and_parse_spans(provider: str, op: str) -> None:
    adapter, client = _build_adapter(provider, op, "ok")
    exp, tp = InMemorySpanExporter(), TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exp))
    rt = OtelObservability(tp.get_tracer("test.adapters"), tp)
    try:
        with use_observability(rt), rt.span(TraceSpanName.PROVIDER):
            fetch_url = "https://x.com/example" if provider == "scrapecreators" else _URL
            await (
                adapter.search(SearchRequest(project_id=_PID, query="q", limit=2))
                if op == "search"
                else adapter.fetch(FetchRequest(project_id=_PID, url=fetch_url))
            )
    finally:
        await client.aclose()
    spans = {s.name: s for s in exp.get_finished_spans()}
    assert set(spans) == {
        TraceSpanName.PROVIDER,
        TraceSpanName.PROVIDER_HTTP,
        TraceSpanName.PROVIDER_PARSE,
    }
    parent, http_s, parse_s = (
        spans[TraceSpanName.PROVIDER],
        spans[TraceSpanName.PROVIDER_HTTP],
        spans[TraceSpanName.PROVIDER_PARSE],
    )
    assert (
        http_s.kind is SpanKind.CLIENT
        and http_s.parent
        and http_s.parent.span_id == parent.context.span_id
    )
    assert (
        http_s.attributes["http.response.status_code"] == 200
        and http_s.attributes["server.address"]
    )
    assert (
        http_s.status.status_code is StatusCode.UNSET
        and "polyweb.request.url" not in http_s.attributes
    )
    assert _SECRET not in repr(http_s.attributes)
    assert (
        parse_s.kind is SpanKind.INTERNAL
        and parse_s.parent
        and parse_s.parent.span_id == parent.context.span_id
    )
    assert (
        parse_s.attributes["polyweb.operation.name"] == op
        and parse_s.attributes["polyweb.response.result_count"] == 1
    )
    assert parse_s.status.status_code is StatusCode.UNSET and (
        op != "fetch" or int(parse_s.attributes["polyweb.response.content_length"]) > 0
    )


@pytest.mark.parametrize(
    ("provider", "mode"),
    [
        ("brave", "http_error"),
        ("brave", "bad_payload"),
        ("brave", "prewire"),
        ("exa", "http_error"),
        ("exa", "bad_payload"),
        ("firecrawl", "http_error"),
        ("firecrawl", "bad_payload"),
        ("parallel", "http_error"),
        ("scrapecreators", "http_error"),
        ("scrapecreators", "bad_payload"),
        ("scrapecreators", "prewire"),
        ("serper", "http_error"),
        ("tavily", "http_error"),
        ("tinyfish", "http_error"),
        ("you", "http_error"),
    ],
)
async def test_adapter_subspans_handle_http_parse_and_prewire_errors(
    provider: str, mode: str
) -> None:
    adapter, client = _build_adapter(provider, "search", mode)
    exp, tp = InMemorySpanExporter(), TracerProvider()
    tp.add_span_processor(SimpleSpanProcessor(exp))
    rt = OtelObservability(tp.get_tracer("test.adapters"), tp)
    opts = (
        SearchProviderOptions(brave=BraveSearchOptions(search_type="llm_context", offset=1))
        if mode == "prewire" and provider == "brave"
        else None
    )
    req_mode = "fast" if mode == "prewire" and provider == "scrapecreators" else None
    try:
        with (
            use_observability(rt),
            pytest.raises(ProviderOperationError),
            rt.span(TraceSpanName.PROVIDER),
        ):
            await adapter.search(
                SearchRequest(project_id=_PID, query="q", mode=req_mode, provider_options=opts)
            )
    finally:
        await client.aclose()
    spans = {s.name: s for s in exp.get_finished_spans()}
    if mode == "prewire":
        assert set(spans) == {TraceSpanName.PROVIDER}
    elif mode == "http_error":
        assert set(spans) == {TraceSpanName.PROVIDER, TraceSpanName.PROVIDER_HTTP}
        assert spans[TraceSpanName.PROVIDER_HTTP].status.status_code is StatusCode.ERROR
    else:
        assert set(spans) == {
            TraceSpanName.PROVIDER,
            TraceSpanName.PROVIDER_HTTP,
            TraceSpanName.PROVIDER_PARSE,
        }
        assert spans[TraceSpanName.PROVIDER_HTTP].status.status_code is StatusCode.UNSET
        assert spans[TraceSpanName.PROVIDER_PARSE].status.status_code is StatusCode.ERROR
        assert spans[TraceSpanName.PROVIDER_PARSE].attributes["error.type"] == "invalid_response"
