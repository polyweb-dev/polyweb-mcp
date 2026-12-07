"""You.com snippet normalization joins every snippet and falls back to contents (POLYWEBMCP-78)."""

from typing import Any

import pytest

from polyweb.models.contracts import SearchRequest
from tests.unit.adapters._youcom_test_support import _wired, _WireRecorder

_PROJECT = "00000000-0000-4000-8000-0000000000aa"


async def _snippet(item: dict[str, Any]) -> str:
    recorder = _WireRecorder(
        search={"results": {"web": [{"title": "T", "url": "https://example.com/a", **item}]}}
    )
    async with _wired(recorder) as adapter:
        response = await adapter.search(SearchRequest(project_id=_PROJECT, query="q"))
    return response.results[0].snippet


async def test_all_snippets_are_joined_in_order_without_blanks_or_duplicates() -> None:
    snippet = await _snippet(
        {"snippets": ["First.", "", "Second.", "  ", "First.", 3, "Third."], "description": "D"}
    )

    assert snippet == "First.\n\nSecond.\n\nThird."


@pytest.mark.parametrize(
    "item,expected",
    [
        ({"snippets": ["", " "], "description": "Desc."}, "Desc."),
        ({"contents": {"highlights": ["H1.", "H2.", "H1."], "markdown": "# M"}}, "H1.\n\nH2."),
        ({"snippets": [], "contents": {"markdown": "# Report\n\nBody"}}, "# Report\n\nBody"),
        ({"contents": {"html": "<main>Ap&#x27;ery <b>1.2</b>0</main>"}}, "Ap'ery 1.20"),
        ({"description": " ", "contents": {"markdown": " "}}, ""),
        ({"contents": "not-a-dict"}, ""),
    ],
)
async def test_falls_back_to_description_then_extraction_contents(
    item: dict[str, Any], expected: str
) -> None:
    assert await _snippet(item) == expected


async def test_contents_metadata_is_kept_when_used_as_snippet() -> None:
    contents = {"highlights": ["Relevant passage."]}
    recorder = _WireRecorder(
        search={"results": {"web": [{"url": "https://example.com/a", "contents": contents}]}}
    )
    async with _wired(recorder) as adapter:
        response = await adapter.search(SearchRequest(project_id=_PROJECT, query="q"))

    assert response.results[0].snippet == "Relevant passage."
    assert response.results[0].metadata["contents"] == contents
