"""Response-replay contracts and compact summaries (POLYWEBMCP-83b)."""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AnyHttpUrl, Field, field_validator

from polyweb.models.contracts import ContractModel, FetchResponse, SearchResponse, parse_decimal

ReplayOperation = Literal["search", "fetch"]
ReplayView = Literal["full", "summary"]
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def is_valid_request_id(value: str) -> bool:
    return bool(REQUEST_ID_RE.fullmatch(value))


class SearchSummaryItem(ContractModel):
    title: str
    url: AnyHttpUrl
    snippet_preview: str = ""


class _SummaryBase(ContractModel):
    provider: str
    cost_usd: Decimal | None = Field(default=None, ge=0)
    latency_ms: int | None = Field(default=None, ge=0)
    cached: bool = False
    total_bytes: int = Field(ge=0)

    @field_validator("cost_usd", mode="before")
    @classmethod
    def _val_cost(cls, v: object) -> Decimal | None:
        return None if v is None else parse_decimal(v)


class SearchResultSummary(_SummaryBase):
    kind: Literal["search"] = "search"
    query: str
    result_count: int = Field(ge=0)
    items: list[SearchSummaryItem] = Field(default_factory=list)


class FetchResultSummary(_SummaryBase):
    kind: Literal["fetch"] = "fetch"
    url: AnyHttpUrl
    title: str | None = None
    status_code: int | None = Field(default=None, ge=100, le=599)
    content_chars: int = Field(ge=0)
    content_preview: str = ""


ResultSummary = Annotated[SearchResultSummary | FetchResultSummary, Field(discriminator="kind")]


class ResultReplayResponse(ContractModel):
    request_id: str
    operation: ReplayOperation
    stored_at: datetime
    expires_at: datetime
    summary: ResultSummary
    result: SearchResponse | FetchResponse | None = None
