from datetime import UTC, datetime
from typing import Any, cast

import pytest
from pydantic import ValidationError

from polyweb.adapters._serper_support import (
    SERPER_SCRAPE_MAX_RESERVATION_CREDITS,
    SERPER_SCRAPE_URL,
    SERPER_SEARCH_BASE_URL,
    build_serper_scrape_payload,
    build_serper_search_payload,
    estimate_serper_search_credits,
    normalize_serper_scrape_response,
    normalize_serper_search_response,
    serper_search_endpoint,
)
from polyweb.models.contracts import FetchRequest, SearchRequest
from polyweb.models.provider_options import (
    FetchProviderOptions,
    SearchProviderOptions,
    SerperFetchOptions,
    SerperSearchOptions,
    SerperSearchType,
)

_ALL_VERTICALS: tuple[SerperSearchType, ...] = (
    "search",
    "news",
    "images",
    "videos",
    "scholar",
    "patents",
    "shopping",
    "places",
    "maps",
)


def test_serper_options_defaults_wiring_and_strict_validation() -> None:
    search_opts = SerperSearchOptions()
    assert search_opts.search_type == "search"
    assert search_opts.gl is None
    assert search_opts.page is None

    fetch_opts = SerperFetchOptions()
    assert fetch_opts.include_markdown is True
    assert fetch_opts.include_links is None
    assert fetch_opts.include_images is None
    assert fetch_opts.include_videos is None

    search_req = SearchRequest.model_validate(
        {
            "query": "polyweb",
            "providerOptions": {
                "serper": {
                    "search_type": "scholar",
                    "gl": "us",
                    "hl": "en",
                    "location": "Austin, Texas, United States",
                    "tbs": "qdr:w",
                    "page": 2,
                    "autocorrect": False,
                    "ll": "@37.7749,-122.4194,14z",
                }
            },
        }
    )
    assert isinstance(search_req.provider_options, SearchProviderOptions)
    assert search_req.provider_options.serper is not None
    assert search_req.provider_options.serper.search_type == "scholar"
    assert search_req.provider_options.serper.page == 2

    fetch_req = FetchRequest.model_validate(
        {
            "url": "https://example.com/article",
            "providerOptions": {
                "serper": {
                    "include_markdown": False,
                    "include_links": True,
                    "include_images": True,
                    "include_videos": False,
                }
            },
        }
    )
    assert isinstance(fetch_req.provider_options, FetchProviderOptions)
    assert fetch_req.provider_options.serper is not None
    assert fetch_req.provider_options.serper.include_markdown is False
    assert fetch_req.provider_options.serper.include_links is True


@pytest.mark.parametrize(
    ("model_cls", "bad_payload"),
    [
        (SerperSearchOptions, {"unknown_field": True}),
        (SerperSearchOptions, {"search_type": "answers"}),
        (SerperSearchOptions, {"page": 0}),
        (SerperSearchOptions, {"page": 101}),
        (SerperSearchOptions, {"gl": ""}),
        (SerperSearchOptions, {"gl": "   "}),
        (SerperSearchOptions, {"gl": "u"}),
        (SerperSearchOptions, {"gl": "x" * 11}),
        (SerperSearchOptions, {"hl": ""}),
        (SerperSearchOptions, {"hl": "   "}),
        (SerperSearchOptions, {"hl": "e"}),
        (SerperSearchOptions, {"hl": "x" * 17}),
        (SerperSearchOptions, {"location": ""}),
        (SerperSearchOptions, {"location": "   "}),
        (SerperSearchOptions, {"location": "x" * 201}),
        (SerperSearchOptions, {"tbs": ""}),
        (SerperSearchOptions, {"tbs": "   "}),
        (SerperSearchOptions, {"tbs": "x" * 65}),
        (SerperSearchOptions, {"ll": ""}),
        (SerperSearchOptions, {"ll": "   "}),
        (SerperSearchOptions, {"ll": "x" * 65}),
        (SerperFetchOptions, {"unknown_field": 1}),
    ],
)
def test_serper_options_reject_invalid_and_extra_fields(
    model_cls: type[SerperSearchOptions] | type[SerperFetchOptions],
    bad_payload: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        model_cls.model_validate(bad_payload)


@pytest.mark.parametrize("vertical", _ALL_VERTICALS)
def test_serper_search_endpoint_for_all_verticals(vertical: SerperSearchType) -> None:
    assert serper_search_endpoint(vertical) == f"{SERPER_SEARCH_BASE_URL}/{vertical}"


def test_serper_search_endpoint_rejects_unknown_vertical() -> None:
    with pytest.raises(ValueError, match="unsupported Serper search_type"):
        serper_search_endpoint(cast(Any, "answers"))


def test_build_serper_search_and_scrape_payloads() -> None:
    default_req = SearchRequest(query="rust async", limit=5)
    endpoint, payload = build_serper_search_payload(default_req, None)
    assert endpoint == "https://google.serper.dev/search"
    assert payload == {"q": "rust async", "num": 5}

    locale_req = SearchRequest(query="coffee", limit=15, country_code="GB", language="en-GB")
    endpoint, payload = build_serper_search_payload(locale_req, None)
    assert endpoint == "https://google.serper.dev/search"
    assert payload == {"q": "coffee", "num": 15, "gl": "gb", "hl": "en-GB"}

    opts = SerperSearchOptions(
        search_type="maps",
        gl="US",
        hl="en",
        location="Austin, Texas, United States",
        tbs="qdr:d",
        page=3,
        autocorrect=True,
        ll="@30.2672,-97.7431,14z",
    )
    endpoint, payload = build_serper_search_payload(locale_req, opts)
    assert endpoint == "https://google.serper.dev/maps"
    assert payload == {
        "q": "coffee",
        "num": 15,
        "gl": "us",
        "hl": "en",
        "location": "Austin, Texas, United States",
        "tbs": "qdr:d",
        "page": 3,
        "autocorrect": True,
        "ll": "@30.2672,-97.7431,14z",
    }

    fetch_req = FetchRequest(url="https://example.com/docs")
    assert SERPER_SCRAPE_URL == "https://scrape.serper.dev"
    assert build_serper_scrape_payload(fetch_req, None) == {
        "url": "https://example.com/docs",
        "includeMarkdown": True,
    }
    assert build_serper_scrape_payload(
        fetch_req,
        SerperFetchOptions(
            include_markdown=False,
            include_links=True,
            include_images=False,
            include_videos=True,
        ),
    ) == {
        "url": "https://example.com/docs",
        "includeMarkdown": False,
        "includeLinks": True,
        "includeImages": False,
        "includeVideos": True,
    }


@pytest.mark.parametrize(
    ("search_type", "payload", "expected_url", "expected_meta_subset", "expected_credits"),
    [
        (
            "search",
            {
                "organic": [
                    {
                        "title": "Python Docs",
                        "link": "https://docs.python.org/3/",
                        "snippet": "Official Python documentation.",
                        "position": 1,
                        "date": "2026-01-10T00:00:00Z",
                        "sitelinks": [
                            {"title": "Tutorial", "link": "https://docs.python.org/3/tutorial/"}
                        ],
                        "rating": None,
                    }
                ],
                "credits": 1,
            },
            "https://docs.python.org/3/",
            {
                "position": 1,
                "date": "2026-01-10T00:00:00Z",
                "sitelinks": [{"title": "Tutorial", "link": "https://docs.python.org/3/tutorial/"}],
            },
            1,
        ),
        (
            "news",
            {
                "news": [
                    {
                        "title": "Market Update",
                        "link": "https://news.example.com/story",
                        "snippet": "Stocks rose today.",
                        "date": "2 hours ago",
                        "source": "Example Wire",
                        "imageUrl": "https://cdn.example.com/thumb.jpg",
                        "position": 1,
                    }
                ],
                "credits": 1,
            },
            "https://news.example.com/story",
            {
                "date": "2 hours ago",
                "source": "Example Wire",
                "imageUrl": "https://cdn.example.com/thumb.jpg",
                "position": 1,
            },
            1,
        ),
        (
            "images",
            {
                "images": [
                    {
                        "title": "Mountain Sunrise",
                        "imageUrl": "https://img.example.com/sunrise.jpg",
                        "source": "PhotoHost",
                        "position": 1,
                    }
                ],
                "credits": 1,
            },
            "https://img.example.com/sunrise.jpg",
            {
                "imageUrl": "https://img.example.com/sunrise.jpg",
                "source": "PhotoHost",
                "position": 1,
            },
            1,
        ),
        (
            "videos",
            {
                "videos": [
                    {
                        "title": "AsyncIO Deep Dive",
                        "link": "https://video.example.com/watch?v=1",
                        "snippet": "Concurrency talk.",
                        "duration": "42:10",
                        "channel": "PyConf",
                        "source": "YouTube",
                        "imageUrl": "https://video.example.com/thumb.jpg",
                        "date": "2025-11-01",
                        "position": 1,
                    }
                ],
                "credits": 1,
            },
            "https://video.example.com/watch?v=1",
            {"duration": "42:10", "channel": "PyConf", "source": "YouTube", "position": 1},
            1,
        ),
        (
            "scholar",
            {
                "organic": [
                    {
                        "title": "Attention Is All You Need",
                        "link": "https://arxiv.org/abs/1706.03762",
                        "publicationInfo": "A Vaswani et al. - NeurIPS, 2017",
                        "snippet": "Transformer architecture.",
                        "year": 2017,
                        "citedBy": 120000,
                        "position": 1,
                    }
                ],
                "credits": 1,
            },
            "https://arxiv.org/abs/1706.03762",
            {
                "publicationInfo": "A Vaswani et al. - NeurIPS, 2017",
                "year": 2017,
                "citedBy": 120000,
            },
            1,
        ),
        (
            "patents",
            {
                "organic": [
                    {
                        "title": "Distributed Consensus System",
                        "link": "https://patents.google.com/patent/US1234567B2/en",
                        "snippet": "Method for fault-tolerant consensus.",
                        "publicationNumber": "US1234567B2",
                        "assignee": "Acme Corp",
                        "inventor": "Jane Doe",
                        "position": 1,
                    }
                ],
                "credits": 1,
            },
            "https://patents.google.com/patent/US1234567B2/en",
            {"publicationNumber": "US1234567B2", "assignee": "Acme Corp", "inventor": "Jane Doe"},
            1,
        ),
        (
            "shopping",
            {
                "shopping": [
                    {
                        "title": "Mechanical Keyboard",
                        "link": "https://shop.example.com/kb-1",
                        "source": "KeyShop",
                        "price": "$149.00",
                        "rating": 4.8,
                        "ratingCount": 312,
                        "imageUrl": "https://shop.example.com/kb.png",
                        "position": 1,
                    }
                ],
                "credits": 2,
            },
            "https://shop.example.com/kb-1",
            {"price": "$149.00", "rating": 4.8, "ratingCount": 312, "source": "KeyShop"},
            2,
        ),
        (
            "places",
            {
                "places": [
                    {
                        "title": "Central Roasters",
                        "website": "https://centralroasters.example.com",
                        "address": "100 Congress Ave, Austin, TX",
                        "latitude": 30.264,
                        "longitude": -97.744,
                        "phoneNumber": "+1 512-555-0100",
                        "rating": 4.7,
                        "ratingCount": 420,
                        "category": "Coffee shop",
                        "types": ["Coffee shop", "Cafe"],
                        "placeId": "ChIJCentralRoasters",
                        "cid": "9876543210",
                        "position": 1,
                    }
                ],
                "credits": 1,
            },
            "https://centralroasters.example.com/",
            {
                "address": "100 Congress Ave, Austin, TX",
                "latitude": 30.264,
                "longitude": -97.744,
                "phoneNumber": "+1 512-555-0100",
                "placeId": "ChIJCentralRoasters",
                "cid": "9876543210",
                "category": "Coffee shop",
                "types": ["Coffee shop", "Cafe"],
            },
            1,
        ),
        (
            "maps",
            {
                "places": [
                    {
                        "title": "Neighborhood Bakery",
                        "address": "200 Oak St, Austin, TX",
                        "latitude": 30.27,
                        "longitude": -97.75,
                        "placeId": "ChIJBakery123",
                        "category": "Bakery",
                        "position": 1,
                    }
                ],
                "ll": "@30.2672,-97.7431,14z",
                "credits": 3,
            },
            "https://www.google.com/maps/place/?q=place_id:ChIJBakery123",
            {"placeId": "ChIJBakery123", "address": "200 Oak St, Austin, TX", "category": "Bakery"},
            3,
        ),
    ],
)
def test_normalize_serper_search_all_nine_verticals(
    search_type: SerperSearchType,
    payload: dict[str, Any],
    expected_url: str,
    expected_meta_subset: dict[str, Any],
    expected_credits: int,
) -> None:
    results, provider_meta, credits = normalize_serper_search_response(
        payload, search_type=search_type, query="test query"
    )
    assert len(results) == 1
    result = results[0]
    assert str(result.url) == expected_url
    assert credits == expected_credits
    assert provider_meta["search_type"] == search_type
    for key, value in expected_meta_subset.items():
        assert result.metadata[key] == value
    assert all(val is not None for val in result.metadata.values())
    if search_type == "search":
        assert result.published_at == datetime(2026, 1, 10, 0, 0, tzinfo=UTC)
    if search_type == "news":
        assert result.published_at is None
        assert result.source == "Example Wire"
    if search_type == "maps":
        assert provider_meta["ll"] == "@30.2672,-97.7431,14z"
        assert result.snippet == "Bakery — 200 Oak St, Austin, TX"


def test_normalize_serper_places_canonical_urls_and_edge_cases() -> None:
    payload: dict[str, Any] = {
        "places": [
            {
                "title": "PlaceId Only",
                "website": "not-a-valid-url",
                "placeId": "ChIJN1t_tDeuEmsRUsoyG83frY4",
                "cid": "111222333",
                "address": "1 Main St",
            },
            {
                "title": "Cid Only Str",
                "cid": "444555666",
            },
            {
                "title": "Cid Only Int",
                "cid": 777888999,
            },
            {
                "title": "Bool Cid",
                "cid": True,
            },
            {
                "title": "Unresolvable Place",
            },
            "not-a-mapping",
        ],
        "credits": True,  # booleans must not be treated as int credits
    }
    results, _, credits = normalize_serper_search_response(
        payload, search_type="places", query="coffee"
    )
    assert [str(r.url) for r in results] == [
        "https://www.google.com/maps/place/?q=place_id:ChIJN1t_tDeuEmsRUsoyG83frY4",
        "https://maps.google.com/?cid=444555666",
        "https://maps.google.com/?cid=777888999",
    ]
    assert "website" not in results[0].metadata
    assert credits is None


@pytest.mark.parametrize(
    "bad_url",
    [
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "ftp://files.example.com/menu.pdf",
        "/relative/path",
        "https://bad host.com",
    ],
)
def test_normalize_serper_rejects_unsafe_or_malformed_urls_and_sanitizes_metadata(
    bad_url: str,
) -> None:
    payload: dict[str, Any] = {
        "places": [
            {
                "title": "Sanitized Place",
                "website": bad_url,
                "link": bad_url,
                "imageUrl": bad_url,
                "thumbnailUrl": bad_url,
                "pdfUrl": bad_url,
                "placeId": "ChIJSanitized123",
                "address": "1 Main St",
            }
        ],
    }
    results, _, _ = normalize_serper_search_response(payload, search_type="places", query="coffee")
    assert len(results) == 1
    assert str(results[0].url) == "https://www.google.com/maps/place/?q=place_id:ChIJSanitized123"
    for url_key in ("website", "imageUrl", "thumbnailUrl", "pdfUrl"):
        assert url_key not in results[0].metadata
    assert results[0].metadata["placeId"] == "ChIJSanitized123"
    assert results[0].metadata["address"] == "1 Main St"


@pytest.mark.parametrize(
    ("search_type", "list_key", "item", "expected_url"),
    [
        (
            "scholar",
            "organic",
            {
                "title": "Paper PDF Only",
                "link": "https://bad host.com",
                "pdfUrl": "https://arxiv.org/pdf/1706.03762.pdf",
            },
            "https://arxiv.org/pdf/1706.03762.pdf",
        ),
        (
            "patents",
            "organic",
            {
                "title": "Patent PDF Only",
                "pdfUrl": "https://patentimages.storage.googleapis.com/us123.pdf",
            },
            "https://patentimages.storage.googleapis.com/us123.pdf",
        ),
        (
            "images",
            "images",
            {
                "title": "Malformed Link Fallback",
                "link": "https://bad host.com",
                "imageUrl": "https://img.example.com/fallback.jpg",
            },
            "https://img.example.com/fallback.jpg",
        ),
    ],
)
def test_normalize_serper_vertical_url_fallbacks(
    search_type: SerperSearchType,
    list_key: str,
    item: dict[str, Any],
    expected_url: str,
) -> None:
    results, _, _ = normalize_serper_search_response(
        {list_key: [item]}, search_type=search_type, query="q"
    )
    assert len(results) == 1
    assert str(results[0].url) == expected_url
    meta_key = "imageUrl" if search_type == "images" else "pdfUrl"
    assert results[0].metadata[meta_key] == expected_url


@pytest.mark.parametrize(
    ("raw_credits", "expected"),
    [
        (0, 0),
        (False, None),
        (True, None),
        (1.5, None),
        ("2", None),
        (-1, None),
    ],
)
def test_normalize_serper_credits_validation_and_non_list_collection(
    raw_credits: Any,
    expected: int | None,
) -> None:
    results, _, credits = normalize_serper_search_response(
        {"organic": "bad", "credits": raw_credits},
        search_type="search",
        query="q",
    )
    assert results == []
    assert credits == expected


def test_normalize_serper_preserves_top_level_serp_features_and_rejects_bad_type() -> None:
    payload: dict[str, Any] = {
        "searchParameters": {"q": "python", "type": "search", "gl": "us"},
        "knowledgeGraph": {"title": "Python", "type": "Programming language"},
        "answerBox": {"answer": "Guido van Rossum", "title": "Creator of Python"},
        "peopleAlsoAsk": [{"question": "What is Python used for?", "snippet": "Web, AI, scripts"}],
        "relatedSearches": [{"query": "python tutorial"}],
        "ll": "@37.7749,-122.4194,14z",
        "organic": [],
        "credits": 1,
    }
    results, provider_meta, credits = normalize_serper_search_response(
        payload, search_type="search", query="python"
    )
    assert results == []
    assert credits == 1
    assert provider_meta == {
        "search_type": "search",
        "searchParameters": payload["searchParameters"],
        "knowledgeGraph": payload["knowledgeGraph"],
        "answerBox": payload["answerBox"],
        "peopleAlsoAsk": payload["peopleAlsoAsk"],
        "relatedSearches": payload["relatedSearches"],
        "ll": "@37.7749,-122.4194,14z",
    }

    with pytest.raises(ValueError, match="unsupported Serper search_type"):
        normalize_serper_search_response({}, search_type=cast(Any, "unknown"), query="q")


def test_normalize_serper_scrape_response() -> None:
    content, title, meta, credits = normalize_serper_scrape_response(
        {
            "markdown": "# Heading\n\nBody text",
            "text": "Heading Body text",
            "metadata": {"title": "Example Title", "description": "Summary"},
            "links": ["https://example.com/a"],
            "images": ["https://example.com/i.png"],
            "videos": ["https://example.com/v.mp4"],
            "credits": 4,
        },
        requested_url="https://example.com",
    )
    assert content == "# Heading\n\nBody text"
    assert title == "Example Title"
    assert meta == {
        "metadata": {"title": "Example Title", "description": "Summary"},
        "links": ["https://example.com/a"],
        "images": ["https://example.com/i.png"],
        "videos": ["https://example.com/v.mp4"],
    }
    assert credits == 4

    # Whitespace markdown falls back to text; optional collections omitted when absent
    content, title, meta, credits = normalize_serper_scrape_response(
        {"markdown": "   ", "text": "Plain text fallback", "credits": -2},
        requested_url="https://example.com",
    )
    assert content == "Plain text fallback"
    assert title is None
    assert meta == {}
    assert credits is None

    # Empty payload falls back to ""
    content, title, meta, credits = normalize_serper_scrape_response(
        {"metadata": {"title": "  "}},
        requested_url="https://example.com",
    )
    assert content == ""
    assert title is None
    assert meta == {"metadata": {"title": "  "}}
    assert credits is None


@pytest.mark.parametrize(
    ("limit", "search_type", "expected"),
    [
        (None, "search", 1),
        (1, "search", 1),
        (10, "search", 1),
        (11, "search", 2),
        (100, "news", 2),
        (10, "places", 1),
        (20, "places", 2),
        (None, "shopping", 2),
        (10, "shopping", 2),
        (25, "shopping", 2),
        (None, "maps", 3),
        (10, "maps", 3),
        (50, "maps", 3),
    ],
)
def test_estimate_serper_search_credits(
    limit: int | None,
    search_type: SerperSearchType,
    expected: int,
) -> None:
    assert estimate_serper_search_credits(limit, search_type) == expected


def test_serper_scrape_max_reservation_credits() -> None:
    assert SERPER_SCRAPE_MAX_RESERVATION_CREDITS == 10
