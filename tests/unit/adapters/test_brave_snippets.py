"""Brave snippet normalization: extra_snippets, HTML stripping, raw opt-in (POLYWEBMCP-78)."""

import httpx

from polyweb.models.contracts import SearchRequest, SearchResponse
from tests.unit.adapters._brave_test_support import brave_adapter

_PROJECT = "00000000-0000-4000-8000-0000000000aa"


class _Runner:
    async def run(self, provider: str, operation):
        return await operation()


def _result(**fields: object) -> dict[str, object]:
    return {"title": "Example", "url": "https://example.com/a", **fields}


async def _search(result: dict[str, object], **brave_options: object) -> SearchResponse:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"web": {"results": [result]}})

    adapter, client = brave_adapter(handler, runner=_Runner(), key="brave-secret")
    provider_options = {"brave": brave_options} if brave_options else None
    try:
        return await adapter.search(
            SearchRequest(project_id=_PROJECT, query="q", provider_options=provider_options)
        )
    finally:
        await client.aclose()


async def test_extra_snippets_join_description_without_duplicates() -> None:
    response = await _search(
        _result(
            description="Lead passage.",
            extra_snippets=["Lead passage.", "Second passage.", "  ", 7, "Third passage."],
        ),
        extra_snippets=True,
    )

    assert response.results[0].snippet == "Lead passage.\n\nSecond passage.\n\nThird passage."


async def test_extra_snippets_are_used_without_description() -> None:
    response = await _search(_result(extra_snippets=["Only extra."]))

    assert response.results[0].snippet == "Only extra."


async def test_default_search_strips_tags_contiguously_and_decodes_entities() -> None:
    response = await _search(
        _result(
            title="Ap&#x27;ery &amp; <strong>zeta</strong>",
            description="<strong>zeta(3)=1.2020569</strong>0 isn&#x27;t &lt;b&gt; a < b",
            extra_snippets=["Ap&#x27;ery <strong>proved</strong> it"],
        )
    )

    result = response.results[0]
    assert result.title == "Ap'ery & zeta"
    assert result.snippet == "zeta(3)=1.20205690 isn't <b> a < b\n\nAp'ery proved it"
    assert "<strong>" not in result.snippet


async def test_text_decorations_false_is_still_clean_text() -> None:
    response = await _search(
        _result(description="<strong>x</strong>&#x27;"), text_decorations=False
    )

    assert response.results[0].snippet == "x'"


async def test_text_decorations_true_preserves_raw_markup() -> None:
    response = await _search(
        _result(
            title="Ap&#x27;ery",
            description="<strong>zeta(3)=1.2020569</strong>0 isn&#x27;t",
            extra_snippets=["<strong>more</strong>"],
        ),
        text_decorations=True,
        extra_snippets=True,
    )

    result = response.results[0]
    assert (
        result.snippet == "<strong>zeta(3)=1.2020569</strong>0 isn&#x27;t\n\n<strong>more</strong>"
    )
    assert result.title == "Ap'ery"
