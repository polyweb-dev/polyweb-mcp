"""Serper.dev on ``google.serper.dev`` (9 search verticals) and ``scrape.serper.dev`` (scrape).

Auth uses ``X-API-KEY`` (HTTP 403 ``{"message": "Unauthorized.", "statusCode": 403}``).
Local JSONL recordings under ``.local-data/`` are consulted via
:class:`~polyweb_provider_mock.corpus.JsonlReplayCorpusLoader` before falling
back to deterministic synthetic responses.
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from http import HTTPStatus
from typing import Any, ClassVar, Final
from urllib.parse import urlsplit

from starlette.requests import Request

from polyweb_provider_mock import content
from polyweb_provider_mock.corpus import JsonlReplayCorpusLoader, ReplayCorpusLoader
from polyweb_provider_mock.models import AccountSeed, KeyFormat, KeySeed, PriceRule, ProviderSeed
from polyweb_provider_mock.providers.base import (
    Credentials,
    ErrorContext,
    ErrorKind,
    MockResponse,
    Operation,
    OperationContext,
    ProviderPlugin,
    header_value,
)
from polyweb_provider_mock.store import MockStore

__all__ = ["PLUGIN", "SerperPlugin"]

_SEARCH_HOSTS: Final = frozenset({"google.serper.dev"})
_SCRAPE_HOSTS: Final = frozenset({"scrape.serper.dev"})
_PRIMARY_FIELD: Final[dict[str, str]] = {
    "search": "organic",
    "news": "news",
    "images": "images",
    "videos": "videos",
    "scholar": "organic",
    "patents": "organic",
    "shopping": "shopping",
    "places": "places",
    "maps": "places",
    "scrape": "text",
}
_SEARCH_OPS: Final = tuple(op for op in _PRIMARY_FIELD if op != "scrape")
_BASE_CREDITS: Final[dict[str, int]] = {"shopping": 2, "maps": 3}
_OPTIONAL_PARAMS: Final = ("gl", "hl", "location", "tbs", "page", "autocorrect", "ll")
_USD_PER_CREDIT: Final = Decimal("0.001")
_DEFAULT_NUM: Final = 10
_MAX_NUM: Final = 100
_DEFAULT_LL: Final = "@37.7749,-122.4194,14z"
_ERRORS: Final[dict[ErrorKind, tuple[int, str]]] = {
    ErrorKind.AUTH_INVALID: (403, "Unauthorized."),
    ErrorKind.AUTH_REVOKED: (403, "Unauthorized."),
    ErrorKind.FORBIDDEN: (403, "Forbidden."),
    ErrorKind.BAD_REQUEST: (400, "Bad Request"),
    ErrorKind.RATE_LIMITED: (429, "Too Many Requests"),
    ErrorKind.QUOTA_EXHAUSTED: (402, "Not enough credits"),
    ErrorKind.SERVER_ERROR: (500, "Internal Server Error"),
    ErrorKind.SERVICE_UNAVAILABLE: (503, "Service Unavailable"),
}
_FACTUAL_RE: Final = re.compile(
    r"(?i)(?:^(?:what|who|when|where|why|how many|how tall|how far|how old|define|"
    r"capital of|population of|speed of)\b|\?$)"
)
_PROCEDURAL_RE: Final = re.compile(r"(?i)^(?:how to|why does|can i|should i)\b")
_CATEGORIES: Final = ("Coffee shop", "Bookstore", "Restaurant", "Software company", "Bakery")
_MERCHANTS: Final = ("Acme Store", "DirectMart", "PrimeGear", "Northwind Supply", "TechDepot")
_DELIVERY: Final = ("Free delivery", "$4.99 delivery", "Free 2-day delivery", "Free by tomorrow")
_CHANNELS: Final = ("TechExplained", "DevChannel", "ScienceDaily", "CodeCraft", "FieldNotes")
_DATES: Final = ("2 hours ago", "5 hours ago", "1 day ago", "3 days ago", "2 weeks ago")


def _json_object(context: OperationContext) -> dict[str, Any] | MockResponse:
    if not context.raw_body.strip():
        return {}
    try:
        parsed = context.json()
    except json.JSONDecodeError:
        return context.error(ErrorKind.BAD_REQUEST, status=400, message="Invalid JSON body")
    if not isinstance(parsed, dict):
        return context.error(
            ErrorKind.BAD_REQUEST, status=400, message="Request body must be a JSON object"
        )
    return parsed


def _valid_url(value: object) -> bool:
    text = value.strip() if isinstance(value, str) else ""
    if not text or any(ch.isspace() for ch in text):
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    host = parts.hostname or ""
    return (
        parts.scheme.lower() in {"http", "https"}
        and bool(host)
        and ("." in host or host == "localhost")
    )


def _is_hard_scrape_url(url: str) -> bool:
    parts = urlsplit(url.strip())
    segs = [s for s in parts.path.lower().split("/") if s]
    return (parts.hostname or "").lower().startswith("hard.") or any(
        s == "hard" or s.startswith("hard-") for s in segs
    )


def _parse_search(
    context: OperationContext, payload: dict[str, Any]
) -> tuple[str, int, int] | MockResponse:
    query = payload.get("q")
    if not isinstance(query, str) or not query.strip():
        return context.error(ErrorKind.BAD_REQUEST, status=400, message="Missing query parameter")
    num = _DEFAULT_NUM if payload.get("num") is None else payload["num"]
    if isinstance(num, bool) or not isinstance(num, int) or not 1 <= num <= _MAX_NUM:
        return context.error(ErrorKind.BAD_REQUEST, status=400, message='Invalid "num" parameter')
    page = 1 if payload.get("page") is None else payload["page"]
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        return context.error(ErrorKind.BAD_REQUEST, status=400, message='Invalid "page" parameter')
    return query, num, page


def _displayed_link(url: str) -> str:
    parts = urlsplit(url)
    segs = [seg for seg in parts.path.split("/") if seg]
    base = f"{parts.scheme}://{parts.netloc}"
    return f"{base} \u203a {' \u203a '.join(segs)}" if segs else base


def _source_name(domain: str) -> str:
    labels = domain.removeprefix("www.").split(".")
    return (labels[-2] if len(labels) > 1 else labels[0]).capitalize()


def _base_hit(index: int, hit: content.SearchHit) -> dict[str, Any]:
    return {"title": hit.title, "link": hit.url, "snippet": hit.snippet, "position": index}


def _build_web(query: str, hits: list[content.SearchHit]) -> dict[str, Any]:
    stripped = query.strip()
    body: dict[str, Any] = {
        "organic": [
            {**_base_hit(i, h), "displayedLink": _displayed_link(h.url)}
            for i, h in enumerate(hits, start=1)
        ]
    }
    if hits and _FACTUAL_RE.search(stripped):
        lead = hits[0]
        body["answerBox"] = {
            "title": lead.title,
            "answer": content.answer(query),
            "snippet": lead.snippet,
            "link": lead.url,
        }
    words = stripped.split()
    if hits and 1 <= len(words) <= 5 and not _PROCEDURAL_RE.match(stripped):
        lead, src = hits[0], _source_name(hits[0].domain)
        body["knowledgeGraph"] = {
            "title": " ".join(w[:1].upper() + w[1:] for w in words),
            "type": "Topic",
            "website": f"https://{lead.domain}/",
            "imageUrl": content.image_urls(lead.domain, 1, "kg", query)[0],
            "description": lead.snippet,
            "descriptionSource": src,
            "descriptionLink": lead.url,
            "attributes": {"Category": "Reference", "Source": src},
        }
    body["peopleAlsoAsk"] = [
        {"question": f"{p} {stripped}?", "snippet": h.snippet, "title": h.title, "link": h.url}
        for p, h in zip(("What is", "How does", "Why use"), hits[:3], strict=False)
    ]
    stem = content.normalize_query(query)
    body["relatedSearches"] = [
        {"query": f"{stem} {s}"} for s in ("guide", "examples", "documentation", "comparison")
    ]
    return body


def _news_item(query: str, i: int, h: content.SearchHit, gen: random.Random) -> dict[str, Any]:
    return {
        **_base_hit(i, h),
        "date": _DATES[gen.randrange(len(_DATES))],
        "source": _source_name(h.domain),
        "imageUrl": content.image_urls(h.domain, 1, "news", h.url)[0],
    }


def _image_item(query: str, i: int, h: content.SearchHit, gen: random.Random) -> dict[str, Any]:
    img = content.image_urls(h.domain, 1, "img", h.url)[0]
    return {
        "title": h.title,
        "imageUrl": img,
        "imageWidth": gen.choice((800, 1024, 1200, 1600)),
        "imageHeight": gen.choice((600, 768, 800, 900)),
        "thumbnailUrl": f"{img}?w=320",
        "source": _source_name(h.domain),
        "domain": h.domain,
        "link": h.url,
        "position": i,
    }


def _video_item(query: str, i: int, h: content.SearchHit, gen: random.Random) -> dict[str, Any]:
    vid = content.hex_id(11, "vid", query, i)
    return {
        **_base_hit(i, h),
        "link": f"https://www.youtube.com/watch?v={vid}",
        "imageUrl": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        "duration": f"{gen.randrange(2, 25)}:{gen.randrange(0, 60):02d}",
        "source": "YouTube",
        "channel": _CHANNELS[i % len(_CHANNELS)],
        "date": _DATES[gen.randrange(len(_DATES))],
    }


def _scholar_item(query: str, i: int, h: content.SearchHit, gen: random.Random) -> dict[str, Any]:
    yr = 2019 + gen.randrange(7)
    return {
        **_base_hit(i, h),
        "publicationInfo": f"A Smith, B Patel - Journal of Research, {yr} - {h.domain}",
        "year": yr,
        "citedBy": gen.randrange(5, 450),
    }


def _patent_item(query: str, i: int, h: content.SearchHit, gen: random.Random) -> dict[str, Any]:
    pn = f"US{11_000_000 + gen.randrange(999_999)}B2"
    return {
        **_base_hit(i, h),
        "link": f"https://patents.google.com/patent/{pn}/en",
        "priorityDate": "2021-03-14",
        "filingDate": "2022-03-10",
        "grantDate": "2024-06-18",
        "publicationDate": "2024-06-18",
        "inventor": f"Alex Rivera, Jordan Kim ({i})",
        "assignee": f"{_source_name(h.domain)} Labs Inc.",
        "publicationNumber": pn,
    }


def _shopping_item(query: str, i: int, h: content.SearchHit, gen: random.Random) -> dict[str, Any]:
    return {
        "title": h.title,
        "source": _MERCHANTS[i % len(_MERCHANTS)],
        "link": h.url,
        "price": f"${gen.randrange(15, 299)}.99",
        "delivery": _DELIVERY[i % len(_DELIVERY)],
        "imageUrl": content.image_urls(h.domain, 1, "shop", h.url)[0],
        "rating": round(3.8 + gen.random() * 1.1, 1),
        "ratingCount": gen.randrange(12, 950),
        "position": i,
    }


def _place_item(query: str, index: int, hit: content.SearchHit, *, maps: bool) -> dict[str, Any]:
    gen = content.rng("serper-place", query, index)
    category = _CATEGORIES[index % len(_CATEGORIES)]
    item: dict[str, Any] = {
        "position": index,
        "title": hit.title,
        "address": f"{100 + index * 17} Market St, San Francisco, CA 94105",
        "latitude": round(37.75 + gen.random() * 0.06, 6),
        "longitude": round(-122.45 + gen.random() * 0.06, 6),
        "rating": round(3.9 + gen.random() * 1.0, 1),
        "ratingCount": gen.randrange(20, 1200),
        "phoneNumber": f"+1 415-555-{1000 + index:04d}",
        "cid": str(10_000_000_000_000_000_000 + gen.randrange(8_999_999_999_999_999_999)),
        "placeId": f"ChIJ{content.hex_id(22, 'place', query, index)}",
    }
    if index % 2 == 1:
        item["website"] = f"https://{hit.domain}/"
    if maps:
        item["type"], item["types"] = category, [category, "Local business"]
    else:
        item["category"] = category
        item["fid"] = f"0x80858064b{index:07x}:0x{content.hex_id(16, 'fid', query, index)}"
    return item


_ItemFn = Callable[[str, int, content.SearchHit, random.Random], dict[str, Any]]
_ITEM_BUILDERS: Final[dict[str, _ItemFn]] = {
    "news": _news_item,
    "images": _image_item,
    "videos": _video_item,
    "scholar": _scholar_item,
    "patents": _patent_item,
    "shopping": _shopping_item,
}


def _build_vertical(
    operation: str, query: str, hits: list[content.SearchHit], request: Mapping[str, Any]
) -> dict[str, Any]:
    if operation == "search":
        return _build_web(query, hits)
    if operation == "places":
        return {"places": [_place_item(query, i, h, maps=False) for i, h in enumerate(hits, 1)]}
    if operation == "maps":
        raw_ll = request.get("ll")
        ll = raw_ll.strip() if isinstance(raw_ll, str) and raw_ll.strip() else _DEFAULT_LL
        return {
            "ll": ll,
            "places": [_place_item(query, i, h, maps=True) for i, h in enumerate(hits, 1)],
        }
    gen = content.rng(f"serper-{operation}", query)
    item_fn = _ITEM_BUILDERS[operation]
    return {_PRIMARY_FIELD[operation]: [item_fn(query, i, h, gen) for i, h in enumerate(hits, 1)]}


def _build_scrape(url: str, request: Mapping[str, Any]) -> dict[str, Any]:
    page, parts = content.page(url), urlsplit(url)
    host, scheme = (parts.hostname or "example.com").lower(), parts.scheme or "https"
    desc = next((line.strip() for line in page.text.splitlines()[1:] if line.strip()), page.title)
    extras: dict[str, Any] = {
        "markdown": page.markdown,
        "links": [f"{scheme}://{host}/", f"{scheme}://{host}/about"],
        "images": list(page.images) or content.image_urls(host, 2, url),
        "videos": [f"https://www.youtube.com/watch?v={content.hex_id(11, 'svid', url)}"],
    }
    included = {k: v for k, v in extras.items() if request.get(f"include{k.capitalize()}") is True}
    return {"text": page.text, **included, "metadata": {"title": page.title, "description": desc}}


def _status_phrase(status: int, fallback: str) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return fallback


class SerperPlugin(ProviderPlugin):
    """Serper.dev Search (9 Google verticals) and Webpage Scrape."""

    name: ClassVar[str] = "serper"
    hosts: ClassVar[frozenset[str]] = _SEARCH_HOSTS | _SCRAPE_HOSTS
    key_format: ClassVar[KeyFormat] = KeyFormat(
        prefix="", body_length=40, alphabet="0123456789abcdef"
    )

    def __init__(self, *, corpus: ReplayCorpusLoader | None = None) -> None:
        self._corpus = corpus

    def operations(self) -> Sequence[Operation]:
        def make_op(op: str) -> Operation:
            async def handler(ctx: OperationContext) -> MockResponse:
                return await self._search(op, ctx)

            return Operation(op, "POST", f"/{op}", handler, hosts=_SEARCH_HOSTS)

        return (
            *(make_op(op) for op in _SEARCH_OPS),
            Operation("scrape", "POST", "/", self._scrape, hosts=_SCRAPE_HOSTS),
        )

    def credentials(self, request: Request, store: MockStore) -> Credentials:
        return Credentials(key=header_value(request, "x-api-key"))

    def default_seed(self) -> ProviderSeed:
        acct = AccountSeed(
            id="serper-free", plan="Free", credit_limit=Decimal(2500), reset_rule="none"
        )
        keys = (
            KeySeed(label="default", account_id="serper-free", env_var="POLYWEB_SERPER_API_KEY"),
            KeySeed(label="secondary", account_id="serper-free"),
        )
        return ProviderSeed(accounts=(acct,), keys=keys)

    def default_pricing(self) -> Sequence[PriceRule]:
        specs = (
            *((op, _BASE_CREDITS.get(op, 1), "request") for op in _SEARCH_OPS),
            ("scrape", 2, "url"),
            ("scrape.hard", 6, "url"),
        )
        return tuple(
            PriceRule(
                provider=self.name,
                operation=op,
                credits_per_unit=Decimal(c),
                usd_per_unit=Decimal(c) * _USD_PER_CREDIT,
                unit=unit,
            )
            for op, c, unit in specs
        )

    def error(self, kind: ErrorKind, context: ErrorContext) -> MockResponse:
        default_status, default_msg = _ERRORS[kind]
        status = context.status or default_status
        message = context.message or (
            default_msg if status == default_status else _status_phrase(status, default_msg)
        )
        body: dict[str, Any] = {"message": message, "statusCode": status}
        if 500 <= status < 600:
            body["credits"] = 0
        retry = 60 if context.retry_after is None else context.retry_after
        headers = (
            {"Retry-After": str(retry)}
            if kind is ErrorKind.RATE_LIMITED and context.retry_after_header
            else {}
        )
        return MockResponse(status=status, body=body, headers=headers)

    def not_found(self, request: Request, status: int) -> MockResponse:
        msg = _status_phrase(status, "Not Found")
        return MockResponse(status, {"message": msg, "statusCode": status})

    def drop_required_field(self, operation: str, body: Any) -> Any:
        victim = _PRIMARY_FIELD.get(operation)
        if isinstance(body, dict) and victim in body:
            return {key: value for key, value in body.items() if key != victim}
        return super().drop_required_field(operation, body)

    def _override(self, context: OperationContext, op: str, key: str) -> tuple[int, Any] | None:
        if (fixture := context.fixture(key, operation=op)) is not None:
            return fixture.status, fixture.body
        loader = self._corpus if self._corpus is not None else JsonlReplayCorpusLoader()
        rec = loader.find_match(self.name, op, key)
        return (rec.status_code, rec.payload) if rec is not None else None

    def _charge_and_reply(
        self,
        context: OperationContext,
        price_op: str,
        units: int,
        override: tuple[int, Any] | None,
        fallback: Callable[[], dict[str, Any]],
    ) -> MockResponse:
        charge = context.charge(price_op, units=units)
        if override is not None and isinstance(override[1], Mapping):
            body = {**override[1]}
            body.setdefault("credits", int(charge.credits))
            return MockResponse(200, body)
        return MockResponse(200, {**fallback(), "credits": int(charge.credits)})

    async def _search(self, operation: str, context: OperationContext) -> MockResponse:
        payload = _json_object(context)
        if isinstance(payload, MockResponse):
            return payload
        req = payload
        parsed = _parse_search(context, req)
        if isinstance(parsed, MockResponse):
            return parsed
        query, num, page = parsed
        context.match_key = content.normalize_query(query)
        override = self._override(context, operation, context.match_key)
        if override is not None and override[0] != 200:
            return MockResponse(status=override[0], body=override[1])
        units = 1 if operation in _BASE_CREDITS else (2 if num > _DEFAULT_NUM else 1)

        def build() -> dict[str, Any]:
            hits = content.search_hits(query, num * page)[num * (page - 1) :]
            extras = {k: req[k] for k in _OPTIONAL_PARAMS if req.get(k) is not None}
            params = {"q": query, "type": operation, "num": num, "engine": "google", **extras}
            return {"searchParameters": params, **_build_vertical(operation, query, hits, req)}

        return self._charge_and_reply(context, operation, units, override, build)

    async def _scrape(self, context: OperationContext) -> MockResponse:
        payload = _json_object(context)
        if isinstance(payload, MockResponse):
            return payload
        url = payload.get("url")
        if not _valid_url(url):
            return context.error(
                ErrorKind.BAD_REQUEST, status=400, message='Invalid "url" parameter'
            )
        clean_url = str(url).strip()
        context.match_key = content.normalize_url(clean_url)
        override = self._override(context, "scrape", context.match_key)
        if override is not None and override[0] != 200:
            return MockResponse(status=override[0], body=override[1])
        replayed = (
            override[1].get("credits") if override and isinstance(override[1], Mapping) else 0
        )
        hard = _is_hard_scrape_url(clean_url) or (
            isinstance(replayed, int) and not isinstance(replayed, bool) and replayed >= 6
        )
        return self._charge_and_reply(
            context,
            "scrape.hard" if hard else "scrape",
            1,
            override,
            lambda: _build_scrape(clean_url, payload),
        )


PLUGIN = SerperPlugin()
