"""Server-side size caps on search responses (POLYWEBMCP-84).

Providers can return far more text than an agent can use: five Firecrawl
markdown results once came to 293k characters and crashed a client sandbox.
The caps apply at the API and MCP boundary, after the cache, so the cache
keeps whole results and each caller gets the size it asked for.

Counting is by characters of text: a result's ``snippet`` first, then the
string values in its ``metadata`` in key order (nested lists and objects
included). ``title`` and ``url`` are never cut, so every result stays
identifiable even when the total is spent. Text past a cap is cut, and the
response is marked ``truncated``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from polyweb.models.contracts import SearchRequest, SearchResponse, SearchResult

__all__ = ["cap_search_response", "effective_caps"]


@dataclass(frozen=True)
class SearchSizeCaps:
    """The caps one request runs under: per result (optional) and in total."""

    per_result: int | None
    total: int


def effective_caps(request: SearchRequest, *, ceiling: int) -> SearchSizeCaps:
    """Combine the request's caps with the server ceiling, which a request can only lower."""

    requested = request.max_chars_total
    total = ceiling if requested is None else min(requested, ceiling)
    per_result = request.max_chars_per_result
    if per_result is not None:
        per_result = min(per_result, total)
    return SearchSizeCaps(per_result=per_result, total=total)


class _Budget:
    """Characters left for one result, drawn down as its text is copied."""

    def __init__(self, chars: int) -> None:
        self.left = chars
        self.cut = False

    def take(self, text: str) -> str:
        if len(text) <= self.left:
            self.left -= len(text)
            return text
        self.cut = True
        kept = text[: self.left]
        self.left = 0
        return kept

    def value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.take(value)
        if isinstance(value, Mapping):
            return {key: self.value(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.value(item) for item in value]
        return value


def _cap_result(result: SearchResult, chars: int) -> tuple[SearchResult, int, bool]:
    budget = _Budget(chars)
    snippet = budget.take(result.snippet)
    metadata = budget.value(result.metadata)
    if not budget.cut:
        return result, chars - budget.left, False
    capped = result.model_copy(update={"snippet": snippet, "metadata": metadata})
    return capped, chars - budget.left, True


def cap_search_response(
    response: SearchResponse, request: SearchRequest, *, ceiling: int
) -> SearchResponse:
    """Return ``response`` cut to the request's caps; unchanged when it already fits."""

    caps = effective_caps(request, ceiling=ceiling)
    remaining = caps.total
    results: list[SearchResult] = []
    truncated = False
    for result in response.results:
        allowance = remaining if caps.per_result is None else min(caps.per_result, remaining)
        capped, used, cut = _cap_result(result, allowance)
        remaining -= used
        truncated = truncated or cut
        results.append(capped)
    if not truncated:
        return response
    return response.model_copy(update={"results": results, "truncated": True})
