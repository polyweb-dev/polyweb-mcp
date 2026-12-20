"""Server-side search size caps (POLYWEBMCP-84): predictable cuts at the boundary."""

import pytest
from pydantic import ValidationError

from polyweb.models.contracts import SearchRequest, SearchResponse, SearchResult
from polyweb.services.search_size_caps import cap_search_response, effective_caps

_PROJECT = "00000000-0000-4000-8000-0000000000aa"


def _request(**caps: int) -> SearchRequest:
    return SearchRequest(project_id=_PROJECT, query="q", **caps)


def _result(n: int, snippet: str, **metadata: object) -> SearchResult:
    return SearchResult(
        title=f"T{n}", url=f"https://example.com/{n}", snippet=snippet, metadata=metadata
    )


def _response(*results: SearchResult) -> SearchResponse:
    return SearchResponse(query="q", results=list(results), provider="firecrawl")


def _chars(result: SearchResult) -> int:
    def count(value: object) -> int:
        if isinstance(value, str):
            return len(value)
        if isinstance(value, dict):
            return sum(count(v) for v in value.values())
        if isinstance(value, list):
            return sum(count(v) for v in value)
        return 0

    return len(result.snippet) + count(result.metadata)


def test_a_response_that_fits_is_returned_unchanged() -> None:
    response = _response(_result(1, "short", text="also short"))
    capped = cap_search_response(response, _request(max_chars_total=100), ceiling=1_000)
    assert capped is response
    assert "truncated" not in capped.model_dump(mode="json")


def test_per_result_cap_cuts_snippet_then_metadata_text() -> None:
    response = _response(
        _result(1, "a" * 6, text="b" * 6, nested={"list": ["c" * 4], "count": 3}),
        _result(2, "d" * 3),
    )
    capped = cap_search_response(response, _request(max_chars_per_result=8), ceiling=1_000)

    first, second = capped.results
    assert first.snippet == "a" * 6
    assert first.metadata == {"text": "bb", "nested": {"list": [""], "count": 3}}
    assert second.snippet == "d" * 3  # under its own allowance: untouched
    assert (first.title, str(first.url)) == ("T1", "https://example.com/1")
    assert capped.truncated is True
    assert capped.model_dump(mode="json")["truncated"] is True


def test_total_cap_spends_in_result_order_and_keeps_every_result() -> None:
    response = _response(*(_result(n, "x" * 40) for n in range(5)))
    capped = cap_search_response(response, _request(max_chars_total=100), ceiling=1_000)

    assert [len(r.snippet) for r in capped.results] == [40, 40, 20, 0, 0]
    assert [r.title for r in capped.results] == ["T0", "T1", "T2", "T3", "T4"]
    assert sum(_chars(r) for r in capped.results) == 100


def test_the_server_ceiling_applies_without_any_request_cap() -> None:
    # The Firecrawl markdown case: five huge results, no caps in the request.
    response = _response(*(_result(n, "m" * 60_000) for n in range(5)))
    capped = cap_search_response(response, _request(), ceiling=200_000)
    assert sum(_chars(r) for r in capped.results) == 200_000
    assert capped.truncated is True


def test_a_request_can_lower_but_not_raise_the_ceiling() -> None:
    assert effective_caps(_request(max_chars_total=50), ceiling=200).total == 50
    assert effective_caps(_request(max_chars_total=5_000), ceiling=200).total == 200
    assert effective_caps(_request(max_chars_per_result=500), ceiling=200).per_result == 200


@pytest.mark.parametrize("field", ["max_chars_per_result", "max_chars_total"])
@pytest.mark.parametrize("value", [0, 2_000_001])
def test_caps_are_validated(field: str, value: int) -> None:
    with pytest.raises(ValidationError):
        SearchRequest(project_id=_PROJECT, query="q", **{field: value})


def test_unset_caps_stay_off_the_wire() -> None:
    # Queue byte budgets and cache keys measure the serialized request.
    bare = SearchRequest(query="q").model_dump(mode="json")
    assert "max_chars_per_result" not in bare
    assert "max_chars_total" not in bare
    capped = SearchRequest(query="q", max_chars_total=5).model_dump(mode="json")
    assert capped["max_chars_total"] == 5
    assert "max_chars_per_result" not in capped
