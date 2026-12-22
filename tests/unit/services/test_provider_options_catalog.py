"""Unit tests for pure progressive providerOptions discovery and route catalogs."""

from __future__ import annotations

import json

import pytest

from polyweb.models.contracts import SearchRequest
from polyweb.services import provider_options_catalog as cat


def test_build_compact_tool_schema_strips_boilerplate_and_compacts_provider_options() -> None:
    raw_req = SearchRequest.model_json_schema()
    defs = raw_req.pop("$defs", {})
    compacted = cat.build_compact_tool_schema(
        "search",
        {"type": "object", "properties": {"request": raw_req}, "$defs": defs},
        discovery_hint="Use describe_provider_options.",
    )
    serialized = json.dumps(compacted)
    assert '"$ref"' not in serialized and '"$defs"' not in serialized
    assert '"title"' not in serialized
    assert '"default": null' not in serialized
    req = compacted["properties"]["request"]
    props = req["properties"]
    assert req["additionalProperties"] is False
    assert req["required"] == ["query"]
    assert props["limit"]["default"] == 10
    assert props["limit"]["minimum"] == 1 and props["limit"]["maximum"] == 100
    assert props["cache_mode"]["enum"] == ["auto", "live", "cached"]
    assert props["mode"]["type"] == ["string", "null"]
    assert set(props["mode"]["enum"]) == {"turbo", "fast", "basic", "advanced", None}
    assert "default" not in props["routing"]
    assert "properties" not in props["providerOptions"]
    assert "Use describe_provider_options." in props["providerOptions"]["description"]


def test_describe_provider_options_overview_detail_query_and_errors() -> None:
    overview = cat.describe_provider_options("search", surface="mcp")
    assert set(overview["providers"]) == set(cat.valid_provider_ids("search"))
    assert "time_range" in overview["providers"]["tavily"]["options"]

    tavily = cat.describe_provider_options("search", provider="tavily", surface="mcp")
    assert tavily["provider"] == "tavily"
    assert '"title"' not in json.dumps(tavily["schema"])
    assert "time_range" in tavily["schema"]["properties"]

    filtered = cat.describe_provider_options(
        "fetch", provider="firecrawl", query="actions", surface="cli"
    )
    assert filtered["matched_options"] == ["actions"]
    assert set(filtered["schema"]["properties"]) == {"actions"}

    recency = cat.describe_provider_options("search", query="recency", surface="mcp")
    assert {"tavily", "brave", "tinyfish", "firecrawl"} <= set(recency["matches"])
    fc_scrape = recency["matches"]["firecrawl"]["properties"].get("scrape_options")
    if fc_scrape is not None:
        assert "actions" not in fc_scrape["properties"]

    with pytest.raises(ValueError, match="supports 'search', not 'fetch'"):
        cat.describe_provider_options("fetch", provider="brave")
    with pytest.raises(ValueError, match="Valid providers:"):
        cat.describe_provider_options("search", provider="unknown_provider")


def test_route_catalog_registration_visibility_and_cleanup() -> None:
    routes = tuple(
        cat.ProviderRouteEntry(
            platform=plat,
            resource=res,
            summary=f"{plat} {res} lookup",
            options=("cursor", "region") if plat == "tiktok" else ("page",),
            tags=(plat, res),
            example={"platform": plat, "resource": res} if plat == "tiktok" else None,
        )
        for plat in ("tiktok", "instagram", "youtube", "reddit", "linkedin")
        for res in ("videos", "posts", "ad_library", "comments", "profile")
    )
    cat.register_route_catalog("search", "synthetic_sc", routes)
    try:
        assert "synthetic_sc" in cat.valid_provider_ids("search")
        raw_req = SearchRequest.model_json_schema()
        defs = raw_req.pop("$defs", {})
        schema = cat.build_compact_tool_schema(
            "search",
            {"type": "object", "properties": {"request": raw_req}, "$defs": defs},
            discovery_hint="Use describe_provider_options.",
        )
        po_desc = schema["properties"]["request"]["properties"]["providerOptions"]["description"]
        assert "synthetic_sc" in po_desc

        idx = cat.describe_provider_options("search", provider="synthetic_sc")
        assert idx["route_count"] == 25 and "routes" not in idx
        assert set(idx["platforms"]) == {"tiktok", "instagram", "youtube", "reddit", "linkedin"}

        found = cat.describe_provider_options(
            "search", provider="synthetic_sc", query="tiktok ad_library", max_routes=3
        )
        assert found["routes"][0]["platform"] == "tiktok"
        assert found["routes"][0]["resource"] == "ad_library"
        assert len(found["routes"]) <= 3
    finally:
        cat.unregister_route_catalog("search", "synthetic_sc")
    assert "synthetic_sc" not in cat.valid_provider_ids("search")
