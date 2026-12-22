"""Unit tests for CLI signature text rendering and secret-safe validation error hints."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from polyweb.models.contracts import FetchRequest, SearchRequest
from polyweb.services import provider_options_catalog as cat
from polyweb.services import provider_options_hints as hints


def test_render_provider_options_text_truncation_hint_and_route_examples() -> None:
    actions = cat.describe_provider_options(
        "fetch", provider="firecrawl", query="actions", surface="cli"
    )
    text_actions = hints.render_provider_options_text(actions)
    assert "fetch providerOptions.firecrawl" in text_actions
    assert "actions: list[{" in text_actions and '"wait"' in text_actions
    # 9 action types (>8) triggers the --schema truncation note.
    assert "pass --schema for full types" in text_actions

    keenable = cat.describe_provider_options("fetch", provider="keenable", surface="cli")
    assert "pass --schema for full types" not in hints.render_provider_options_text(keenable)

    routes = (
        cat.ProviderRouteEntry(
            platform="tiktok",
            resource="ad_library",
            summary="TikTok ads",
            options=("region",),
            example={"platform": "tiktok", "resource": "ad_library", "region": "GB"},
        ),
    )
    found = cat.describe_provider_options(
        "search",
        provider="scrapecreators",
        query="tiktok ad_library",
        surface="cli",
        route_catalogs={("search", "scrapecreators"): routes},
    )
    rtext = hints.render_provider_options_text(found)
    assert "tiktok.ad_library" in rtext
    assert 'example: {"platform":"tiktok","resource":"ad_library","region":"GB"}' in rtext

    # Overview, platform-index, and cross-provider match rendering (including zero-match & routes).
    catalog = {("search", "scrapecreators"): routes}
    overview_text = hints.render_provider_options_text(
        cat.describe_provider_options("search", surface="cli", route_catalogs=catalog)
    )
    assert "scrapecreators:" in overview_text and "[tiktok]" in overview_text
    assert "tavily:" in overview_text and "keys:" in overview_text

    index_text = hints.render_provider_options_text(
        cat.describe_provider_options(
            "search", provider="scrapecreators", surface="cli", route_catalogs=catalog
        )
    )
    assert "tiktok: ad_library" in index_text

    matches_text = hints.render_provider_options_text(
        cat.describe_provider_options(
            "search", query="tiktok", surface="cli", route_catalogs=catalog
        )
    )
    assert "scrapecreators (1 routes):" in matches_text and "tiktok.ad_library" in matches_text

    prop_matches = hints.render_provider_options_text(
        cat.describe_provider_options("fetch", query="actions", surface="cli")
    )
    assert "firecrawl:" in prop_matches and "pass --schema for full types" in prop_matches

    empty_matches = hints.render_provider_options_text(
        cat.describe_provider_options("search", query="xqzvnonexistent", surface="cli")
    )
    assert "No search providerOptions matched" in empty_matches


def test_format_request_validation_error_hints_and_secret_redaction() -> None:
    secret_key = "fs_live_do_not_echo_999"
    jwt_key = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.signature_part_xyz"
    cases = [
        (
            "search",
            SearchRequest,
            {"query": "x", "provider": secret_key},
            "mcp",
            ('routing={"mode":"require"|"prefer","providers":[...]}', "extra_forbidden"),
        ),
        (
            "search",
            SearchRequest,
            {"query": "x", "providerOptions": {"tavily": {"timeRange": secret_key}}},
            "mcp",
            (
                "did you mean 'time_range'?",
                "describe_provider_options(operation='search', provider='tavily')",
            ),
        ),
        (
            "search",
            SearchRequest,
            {"query": "x", "providerOptions": {"brave": {"max_tokens": 4096}}},
            "cli",
            ("did you mean 'maximum_number_of_tokens'?", "polyweb options search brave"),
        ),
        (
            "search",
            SearchRequest,
            {"query": "x", "providerOptions": {"exa": {"highlights": True}}},
            "mcp",
            ("belongs under 'exa.contents.highlights'", "provider='exa'"),
        ),
        (
            "fetch",
            FetchRequest,
            {
                "url": "https://example.com",
                "providerOptions": {"firecrawl": {"onlyMainContent": True}},
            },
            "cli",
            ("did you mean 'only_main_content'?", "polyweb options fetch firecrawl"),
        ),
        (
            "fetch",
            FetchRequest,
            {"url": "https://example.com", "providerOptions": {"brave": {"freshness": "pd"}}},
            "mcp",
            (
                "'brave' supports 'search', not 'fetch'",
                "describe_provider_options(operation='fetch')",
            ),
        ),
        (
            "search",
            SearchRequest,
            {"query": "x", "providerOptions": {secret_key: {}}, jwt_key: "v"},
            "mcp",
            ("[REDACTED]", "extra_forbidden"),
        ),
        (
            "search",
            SearchRequest,
            {
                "query": "x",
                "providerOptions": {
                    "tinyfish": {"recency_minutes": 30, "after_date": "2025-01-01"}
                },
            },
            "cli",
            ("providerOptions.tinyfish", "recency_minutes"),
        ),
    ]
    for op, cls, body, surface, expected in cases:
        with pytest.raises(ValidationError) as ei:
            cls.model_validate(body)
        msg = hints.format_request_validation_error(ei.value, operation=op, surface=surface)
        assert secret_key not in msg and jwt_key not in msg
        assert "errors.pydantic.dev" not in msg
        for needle in expected:
            assert needle in msg
