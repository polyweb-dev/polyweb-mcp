"""Serper.dev plugin wire behavior through the in-process app."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from polyweb_provider_mock.faults import FaultKind, FaultParams, FaultSpec
from polyweb_provider_mock.providers import discover
from polyweb_provider_mock.providers.base import ErrorContext, ErrorKind
from polyweb_provider_mock.store import MockStore

_SEARCH_HOST = {"Host": "google.serper.dev"}
_SCRAPE_HOST = {"Host": "scrape.serper.dev"}


@pytest.fixture
def serper_key(store: MockStore) -> str:
    return next(key.key for key in store.keys("serper") if key.label == "default")


@pytest.fixture
def search_headers(serper_key: str) -> dict[str, str]:
    return {**_SEARCH_HOST, "X-API-KEY": serper_key}


@pytest.fixture
def scrape_headers(serper_key: str) -> dict[str, str]:
    return {**_SCRAPE_HOST, "X-API-KEY": serper_key}


async def test_discovery_seed_host_isolation_and_not_found(
    client: httpx.AsyncClient,
    store: MockStore,
    serper_key: str,
    search_headers: dict[str, str],
    scrape_headers: dict[str, str],
) -> None:
    plugin = discover()["serper"]
    assert plugin.hosts == frozenset({"google.serper.dev", "scrape.serper.dev"})
    assert serper_key.startswith("mock") and len(serper_key) == 40
    assert ("POLYWEB_SERPER_API_KEY", serper_key) in store.export_keys()

    wrong_host_search = await client.post("/search", json={"q": "x"}, headers=scrape_headers)
    wrong_host_scrape = await client.post(
        "/", json={"url": "https://example.com"}, headers=search_headers
    )
    wrong_method = await client.get("/search", headers=search_headers)

    assert wrong_host_search.status_code == 404
    assert wrong_host_search.json() == {"message": "Not Found", "statusCode": 404}
    assert wrong_host_scrape.status_code == 404
    assert wrong_method.status_code == 405
    assert wrong_method.json() == {"message": "Method Not Allowed", "statusCode": 405}


@pytest.mark.parametrize(
    ("host", "path", "payload", "extra_headers", "expected_label"),
    [
        (_SEARCH_HOST, "/search", {"q": "python"}, {}, "missing-key"),
        (_SEARCH_HOST, "/search", {"q": "python"}, {"X-API-KEY": "   "}, "missing-key"),
        (_SEARCH_HOST, "/search", {"q": "python"}, {"X-API-KEY": "bad-key"}, "invalid-key"),
        (_SCRAPE_HOST, "/", {"url": "https://example.com"}, {}, "missing-key"),
        (
            _SCRAPE_HOST,
            "/",
            {"url": "https://example.com"},
            {"X-API-KEY": "bad-key"},
            "invalid-key",
        ),
    ],
)
async def test_auth_rejects_missing_or_invalid_keys_with_403(
    client: httpx.AsyncClient,
    store: MockStore,
    host: dict[str, str],
    path: str,
    payload: dict[str, Any],
    extra_headers: dict[str, str],
    expected_label: str,
) -> None:
    response = await client.post(path, json=payload, headers={**host, **extra_headers})

    assert response.status_code == 403
    assert response.json() == {"message": "Unauthorized.", "statusCode": 403}
    assert store.account("serper").credits_used == 0
    entry = store.log_tail("serper")[-1]
    assert entry.key_label == expected_label
    if "X-API-KEY" in extra_headers:
        assert entry.request_summary["headers"]["x-api-key"] == "<redacted>"


async def test_revoked_key_returns_403(
    client: httpx.AsyncClient, store: MockStore, search_headers: dict[str, str]
) -> None:
    store.set_key_status("serper", "default", "revoked")
    response = await client.post("/search", json={"q": "python"}, headers=search_headers)
    assert response.status_code == 403
    assert response.json() == {"message": "Unauthorized.", "statusCode": 403}


async def test_web_search_shapes_entity_factual_params_and_pagination(
    client: httpx.AsyncClient, store: MockStore, search_headers: dict[str, str]
) -> None:
    entity_resp = await client.post(
        "/search",
        json={
            "q": "Apple Inc",
            "num": 3,
            "gl": "us",
            "hl": "en",
            "location": "Cupertino, CA",
            "tbs": "qdr:m",
            "page": 1,
            "autocorrect": True,
        },
        headers=search_headers,
    )
    entity = entity_resp.json()
    assert entity_resp.status_code == 200
    assert entity["credits"] == 1
    assert entity["searchParameters"] == {
        "q": "Apple Inc",
        "type": "search",
        "num": 3,
        "engine": "google",
        "gl": "us",
        "hl": "en",
        "location": "Cupertino, CA",
        "tbs": "qdr:m",
        "page": 1,
        "autocorrect": True,
    }
    assert len(entity["organic"]) == 3
    assert set(entity["organic"][0]) == {"title", "link", "displayedLink", "snippet", "position"}
    assert [item["position"] for item in entity["organic"]] == [1, 2, 3]
    assert "knowledgeGraph" in entity and "answerBox" not in entity
    assert len(entity["peopleAlsoAsk"]) == 3 and len(entity["relatedSearches"]) == 4

    factual = (
        await client.post(
            "/search",
            json={"q": "What is the speed of light?"},
            headers=search_headers,
        )
    ).json()
    assert "answerBox" in factual and {"title", "answer", "snippet", "link"} <= set(
        factual["answerBox"]
    )

    procedural = (
        await client.post(
            "/search",
            json={"q": "how to install python packages cleanly on ubuntu linux"},
            headers=search_headers,
        )
    ).json()
    assert "knowledgeGraph" not in procedural and "answerBox" not in procedural

    page2 = (
        await client.post(
            "/search", json={"q": "Apple Inc", "num": 3, "page": 2}, headers=search_headers
        )
    ).json()
    assert [r["link"] for r in page2["organic"]] != [r["link"] for r in entity["organic"]]
    assert store.account("serper").credits_used == 4


@pytest.mark.parametrize(
    ("endpoint", "list_key", "required_fields", "expected_credits"),
    [
        (
            "news",
            "news",
            {"title", "link", "snippet", "date", "source", "imageUrl", "position"},
            1,
        ),
        (
            "images",
            "images",
            {
                "title",
                "imageUrl",
                "imageWidth",
                "imageHeight",
                "thumbnailUrl",
                "source",
                "domain",
                "link",
                "position",
            },
            1,
        ),
        (
            "videos",
            "videos",
            {
                "title",
                "link",
                "snippet",
                "imageUrl",
                "duration",
                "source",
                "channel",
                "date",
                "position",
            },
            1,
        ),
        (
            "scholar",
            "organic",
            {"title", "link", "publicationInfo", "snippet", "year", "citedBy", "position"},
            1,
        ),
        (
            "patents",
            "organic",
            {
                "title",
                "link",
                "snippet",
                "priorityDate",
                "filingDate",
                "grantDate",
                "publicationDate",
                "inventor",
                "assignee",
                "publicationNumber",
                "position",
            },
            1,
        ),
        (
            "shopping",
            "shopping",
            {
                "title",
                "source",
                "link",
                "price",
                "delivery",
                "imageUrl",
                "rating",
                "ratingCount",
                "position",
            },
            2,
        ),
        (
            "places",
            "places",
            {
                "position",
                "title",
                "address",
                "latitude",
                "longitude",
                "rating",
                "ratingCount",
                "category",
                "phoneNumber",
                "cid",
                "fid",
                "placeId",
            },
            1,
        ),
        (
            "maps",
            "places",
            {
                "position",
                "title",
                "address",
                "latitude",
                "longitude",
                "rating",
                "ratingCount",
                "type",
                "types",
                "phoneNumber",
                "cid",
                "placeId",
            },
            3,
        ),
    ],
)
async def test_all_search_verticals_shapes_and_credits(
    client: httpx.AsyncClient,
    store: MockStore,
    search_headers: dict[str, str],
    endpoint: str,
    list_key: str,
    required_fields: set[str],
    expected_credits: int,
) -> None:
    payload: dict[str, Any] = {"q": "coffee san francisco", "num": 4}
    if endpoint == "maps":
        payload["ll"] = "@37.78,-122.41,15z"
    response = await client.post(f"/{endpoint}", json=payload, headers=search_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["credits"] == expected_credits
    assert body["searchParameters"]["type"] == endpoint
    assert body["searchParameters"]["engine"] == "google"
    assert body["searchParameters"]["num"] == 4
    items = body[list_key]
    assert len(items) == 4
    assert required_fields <= set(items[0])
    assert store.account("serper").credits_used == expected_credits

    if endpoint in {"places", "maps"}:
        assert any("website" in place for place in items)
        assert any("website" not in place for place in items)
    if endpoint == "maps":
        assert body["ll"] == "@37.78,-122.41,15z"
        assert body["searchParameters"]["ll"] == "@37.78,-122.41,15z"


async def test_extended_num_credits_and_quota_exhaustion(
    client: httpx.AsyncClient, store: MockStore, search_headers: dict[str, str]
) -> None:
    extended = await client.post(
        "/search", json={"q": "distributed systems", "num": 15}, headers=search_headers
    )
    assert extended.status_code == 200
    assert extended.json()["credits"] == 2
    assert len(extended.json()["organic"]) == 15
    assert store.account("serper").credits_used == 2

    store.set_credits("serper", Decimal(0), used=Decimal(2))
    exhausted = await client.post("/search", json={"q": "blocked"}, headers=search_headers)
    assert exhausted.status_code == 402
    assert exhausted.json() == {"message": "Not enough credits", "statusCode": 402}
    assert store.account("serper").credits_used == 2


async def test_scrape_options_and_hard_page_credits(
    client: httpx.AsyncClient, store: MockStore, scrape_headers: dict[str, str]
) -> None:
    minimal = await client.post(
        "/", json={"url": "https://example.com/hardware"}, headers=scrape_headers
    )
    minimal_body = minimal.json()
    assert minimal.status_code == 200
    assert minimal_body["credits"] == 2
    assert isinstance(minimal_body["text"], str) and minimal_body["text"]
    assert set(minimal_body["metadata"]) == {"title", "description"}
    for omitted in ("markdown", "links", "images", "videos"):
        assert omitted not in minimal_body

    rich = await client.post(
        "/",
        json={
            "url": "https://docs.python.org/3/library/asyncio.html",
            "includeMarkdown": True,
            "includeLinks": True,
            "includeImages": True,
            "includeVideos": True,
        },
        headers=scrape_headers,
    )
    rich_body = rich.json()
    assert rich.status_code == 200 and rich_body["credits"] == 2
    assert rich_body["markdown"].startswith("# ")
    assert len(rich_body["links"]) >= 1
    assert len(rich_body["images"]) >= 1
    assert len(rich_body["videos"]) >= 1

    hard_host = await client.post(
        "/", json={"url": "https://hard.example.com/challenge"}, headers=scrape_headers
    )
    hard_path = await client.post(
        "/", json={"url": "https://example.com/hard-page"}, headers=scrape_headers
    )
    assert hard_host.status_code == 200 and hard_host.json()["credits"] == 6
    assert hard_path.status_code == 200 and hard_path.json()["credits"] == 6
    assert store.account("serper").credits_used == 16


@pytest.mark.parametrize(
    ("host", "path", "raw_body", "expected_message"),
    [
        (_SEARCH_HOST, "/search", b"", "Missing query parameter"),
        (_SEARCH_HOST, "/search", b"{}", "Missing query parameter"),
        (_SEARCH_HOST, "/search", b'{"q": "   "}', "Missing query parameter"),
        (_SEARCH_HOST, "/search", b'{"q": 123}', "Missing query parameter"),
        (_SEARCH_HOST, "/search", b'{"q": "ok", "num": 0}', 'Invalid "num" parameter'),
        (_SEARCH_HOST, "/search", b'{"q": "ok", "num": true}', 'Invalid "num" parameter'),
        (_SEARCH_HOST, "/search", b'{"q": "ok", "page": 0}', 'Invalid "page" parameter'),
        (_SEARCH_HOST, "/search", b"{bad json", "Invalid JSON body"),
        (_SEARCH_HOST, "/search", b"[]", "Request body must be a JSON object"),
        (_SCRAPE_HOST, "/", b"{}", 'Invalid "url" parameter'),
        (_SCRAPE_HOST, "/", b'{"url": "ftp://example.com"}', 'Invalid "url" parameter'),
        (_SCRAPE_HOST, "/", b'{"url": "not-a-url"}', 'Invalid "url" parameter'),
        (_SCRAPE_HOST, "/", b'{"url": "https://bad url.com"}', 'Invalid "url" parameter'),
        (_SCRAPE_HOST, "/", b"{bad json", "Invalid JSON body"),
        (_SCRAPE_HOST, "/", b"http://[::1", "Invalid JSON body"),
        (_SCRAPE_HOST, "/", b'{"url": "http://[::1"}', 'Invalid "url" parameter'),
    ],
)
async def test_validation_errors_are_400_and_free(
    client: httpx.AsyncClient,
    store: MockStore,
    serper_key: str,
    host: dict[str, str],
    path: str,
    raw_body: bytes,
    expected_message: str,
) -> None:
    response = await client.post(
        path,
        content=raw_body,
        headers={**host, "X-API-KEY": serper_key, "content-type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json() == {"message": expected_message, "statusCode": 400}
    assert store.account("serper").credits_used == 0


@pytest.mark.parametrize(
    ("spec", "status", "check"),
    [
        (
            FaultSpec(kind=FaultKind.RATE_LIMIT, params=FaultParams(retry_after=12)),
            429,
            lambda r: (
                r.headers["retry-after"] == "12"
                and r.json() == {"message": "Too Many Requests", "statusCode": 429}
            ),
        ),
        (
            FaultSpec(kind=FaultKind.QUOTA_EXHAUSTED),
            402,
            lambda r: r.json() == {"message": "Not enough credits", "statusCode": 402},
        ),
        (
            FaultSpec(kind=FaultKind.AUTH_INVALID),
            403,
            lambda r: r.json() == {"message": "Unauthorized.", "statusCode": 403},
        ),
        (
            FaultSpec(kind=FaultKind.HTTP_ERROR, params=FaultParams(status=500)),
            500,
            lambda r: (
                r.json() == {"message": "Internal Server Error", "statusCode": 500, "credits": 0}
            ),
        ),
        (
            FaultSpec(kind=FaultKind.OUTAGE, params=FaultParams(status=503)),
            503,
            lambda r: (
                r.json() == {"message": "Service Unavailable", "statusCode": 503, "credits": 0}
            ),
        ),
        (
            FaultSpec(kind=FaultKind.OUTAGE, params=FaultParams(status=502)),
            502,
            lambda r: r.json() == {"message": "Bad Gateway", "statusCode": 502, "credits": 0},
        ),
    ],
)
async def test_fault_injection_and_malformed_damage(
    client: httpx.AsyncClient,
    store: MockStore,
    search_headers: dict[str, str],
    scrape_headers: dict[str, str],
    spec: FaultSpec,
    status: int,
    check: Any,
) -> None:
    store.add_fault(spec.model_copy(update={"provider": "serper", "operation": "search"}))
    response = await client.post("/search", json={"q": "fault test"}, headers=search_headers)
    assert response.status_code == status and check(response)
    assert store.account("serper").credits_used == 0

    store.clear_faults()
    store.add_fault(
        FaultSpec(
            provider="serper",
            kind=FaultKind.MALFORMED,
            params=FaultParams.model_validate({"variant": "missing_field"}),
        )
    )
    damaged_search = await client.post("/search", json={"q": "damage"}, headers=search_headers)
    damaged_scrape = await client.post(
        "/", json={"url": "https://example.com"}, headers=scrape_headers
    )
    assert "organic" not in damaged_search.json() and "searchParameters" in damaged_search.json()
    assert "text" not in damaged_scrape.json() and "metadata" in damaged_scrape.json()


async def test_jsonl_replay_corpus_and_fixture_precedence(
    client: httpx.AsyncClient,
    store: MockStore,
    search_headers: dict[str, str],
    scrape_headers: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recordings = tmp_path / "serper-recordings"
    recordings.mkdir()
    rows = [
        {
            "provider": "serper",
            "operation": "search",
            "query": "recorded query",
            "status_code": 200,
            "payload": {
                "searchParameters": {"q": "recorded query", "type": "search", "engine": "google"},
                "organic": [
                    {"title": "From JSONL", "link": "https://rec.example/1", "position": 1}
                ],
                "credits": 1,
            },
        },
        {
            "provider": "serper",
            "operation": "scrape",
            "url": "https://replayed.example/page",
            "status_code": 200,
            "payload": {
                "text": "Recorded scrape text",
                "metadata": {"title": "Recorded", "description": "From JSONL"},
                "credits": 6,
            },
        },
        {
            "provider": "serper",
            "operation": "search",
            "query": "recorded error",
            "status_code": 500,
            "payload": {"message": "Upstream error", "statusCode": 500, "credits": 0},
        },
    ]
    (recordings / "serper_responses.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )
    monkeypatch.setenv("POLYWEB_MOCK_DATA_DIR", str(tmp_path))

    replayed_search = await client.post(
        "/search", json={"q": "  RECORDED  query "}, headers=search_headers
    )
    assert replayed_search.status_code == 200
    assert replayed_search.json()["organic"][0]["title"] == "From JSONL"

    replayed_scrape = await client.post(
        "/", json={"url": "https://REPLAYED.example/page"}, headers=scrape_headers
    )
    assert replayed_scrape.status_code == 200
    assert replayed_scrape.json()["text"] == "Recorded scrape text"
    assert replayed_scrape.json()["credits"] == 6
    assert store.account("serper").credits_used == 7

    replayed_err = await client.post(
        "/search", json={"q": "recorded error"}, headers=search_headers
    )
    assert replayed_err.status_code == 500
    assert store.account("serper").credits_used == 7

    store.save_fixture(
        "serper",
        "search",
        "recorded query",
        {"searchParameters": {"q": "recorded query"}, "organic": [{"title": "From Fixture"}]},
    )
    override = await client.post("/search", json={"q": "recorded query"}, headers=search_headers)
    assert override.status_code == 200
    assert override.json()["organic"][0]["title"] == "From Fixture"
    assert override.json()["credits"] == 1

    store.save_fixture(
        "serper",
        "scrape",
        "https://replayed.example/page",
        {"message": "Scrape blocked", "statusCode": 502, "credits": 0},
        status=502,
    )
    err_fixture = await client.post(
        "/", json={"url": "https://replayed.example/page"}, headers=scrape_headers
    )
    assert err_fixture.status_code == 502


def test_error_fallback_for_nonstandard_status() -> None:
    from starlette.requests import Request

    plugin = discover()["serper"]
    resp = plugin.error(ErrorKind.SERVER_ERROR, ErrorContext(operation="search", status=599))
    assert resp.status == 599 and resp.body["credits"] == 0
    dummy_req = Request({"type": "http", "headers": []})
    assert plugin.not_found(dummy_req, 599).body == {"message": "Not Found", "statusCode": 599}
    assert plugin.drop_required_field("unknown", {"a": 1}) == {}
