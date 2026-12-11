"""Behavior tests for local replay corpus loading and recordings path resolution."""

from __future__ import annotations

import json
from pathlib import Path

from polyweb_provider_mock.corpus import (
    JsonlReplayCorpusLoader,
    ReplayCorpusLoader,
    ReplayCorpusRecord,
    default_mock_data_dir,
    normalize_corpus_key,
    resolve_mock_data_dir,
    resolve_recordings_dir,
)


def _write_jsonl(path: Path, lines: list[str | dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = [line if isinstance(line, str) else json.dumps(line) for line in lines]
    path.write_text("\n".join(rendered) + "\n", encoding="utf-8")


def test_jsonl_loader_satisfies_protocol_and_filters_by_provider_and_operation(
    tmp_path: Path,
) -> None:
    _write_jsonl(
        tmp_path / "canonical.jsonl",
        [
            {
                "provider": "Tavily",
                "operation": "Search",
                "key": "  Python   AsyncIO  ",
                "status_code": 200,
                "payload": {"results": [{"url": "https://docs.python.org/3/library/asyncio.html"}]},
                "recorded_at": "2026-12-11T10:00:00Z",
            },
            {
                "provider": "tavily",
                "operation": "fetch",
                "key": " HTTPS://Docs.Python.ORG/3/Library/AsyncIO.html ",
                "status_code": 200,
                "payload": {"raw_content": "asyncio docs"},
                "recorded_at": "2026-12-11T10:01:00Z",
            },
            {
                "provider": "exa",
                "operation": "search",
                "key": "python asyncio",
                "status_code": 200,
                "payload": {"results": [{"id": "exa-1"}]},
                "recorded_at": "2026-12-11T10:02:00Z",
            },
        ],
    )

    loader = JsonlReplayCorpusLoader(tmp_path)
    assert isinstance(loader, ReplayCorpusLoader)

    tavily_searches = loader.load_records("tavily", "search")
    assert tavily_searches == (
        ReplayCorpusRecord(
            provider="tavily",
            operation="search",
            key="python asyncio",
            status_code=200,
            payload={"results": [{"url": "https://docs.python.org/3/library/asyncio.html"}]},
            recorded_at="2026-12-11T10:00:00Z",
        ),
    )

    search_hit = loader.find_match("TAVILY", "SEARCH", "python   asyncio")
    assert search_hit == tavily_searches[0]

    # URL matching normalizes scheme and host while preserving case-sensitive path segments.
    fetch_hit = loader.find_match(
        "tavily", "fetch", "https://DOCS.PYTHON.ORG/3/Library/AsyncIO.html"
    )
    assert fetch_hit is not None
    assert fetch_hit.key == "https://docs.python.org/3/Library/AsyncIO.html"
    assert fetch_hit.payload == {"raw_content": "asyncio docs"}
    assert (
        loader.find_match("tavily", "fetch", "https://docs.python.org/3/library/asyncio.html")
        is None
    )
    assert loader.find_match("tavily", "search", "unrecorded query") is None
    assert loader.find_match("tavily", "search", "   ") is None


def test_jsonl_loader_handles_provider_responses_and_jev_recording_schemas(
    tmp_path: Path,
) -> None:
    """Synthetic samples matching .local-data/cache-corpora and systemone-jev JSONL schemas."""

    _write_jsonl(
        tmp_path / "cache-corpora" / "provider_responses.jsonl",
        [
            # Raw upstream capture present (prefers raw_body for mock HTTP replay)
            {
                "provider": "tavily",
                "auth_mode": "keyed",
                "operation": "search",
                "case_id": "search_01",
                "category": "evergreen",
                "query": "  SQLite WAL   mode ",
                "url": None,
                "status_code": 200,
                "latency_ms": 142.5,
                "ok": True,
                "error": None,
                "normalized_response": {"provider": "tavily", "results": [{"title": "Normalized"}]},
                "http_captures": [
                    {
                        "method": "POST",
                        "url": "https://api.tavily.com/search",
                        "status_code": 200,
                        "http_latency_ms": 139.0,
                        "raw_body_bytes": 64,
                        "response_headers": {"content-type": "application/json"},
                        "raw_body": {"query": "SQLite WAL mode", "results": [{"title": "Raw"}]},
                    }
                ],
            },
            # SDK-based provider without http_captures falls back to normalized_response
            {
                "provider": "exa",
                "auth_mode": "keyed",
                "operation": "fetch",
                "case_id": "fetch_01",
                "category": "docs",
                "query": None,
                "url": "HTTPS://Example.COM/Docs/Guide",
                "status_code": 200,
                "latency_ms": 210.0,
                "ok": True,
                "error": None,
                "normalized_response": {"url": "https://example.com/Docs/Guide", "text": "Guide"},
                "http_captures": [],
            },
            # Error-only record with no capture or normalized response preserves status and error
            {
                "provider": "brave",
                "auth_mode": "keyed",
                "operation": "search",
                "case_id": "search_quota",
                "category": "fault",
                "query": "quota test",
                "url": None,
                "status_code": 402,
                "latency_ms": 48.0,
                "ok": False,
                "error": "quota_exhausted",
                "normalized_response": None,
                "http_captures": [],
            },
        ],
    )
    _write_jsonl(
        tmp_path / "systemone-jev" / "recordings.jsonl",
        [
            {
                "index": 1,
                "bucket": "evergreen",
                "expected_volatility": "low",
                "note": "docs query",
                "request": {
                    "method": "POST",
                    "url": "https://openrouter.ai/api/v1/chat/completions",
                    "headers": {"content-type": "application/json"},
                    "body": {
                        "model": "systemone/jev-1.14",
                        "state": {
                            "operation": "search",
                            "query": "  RFC 9110 HTTP   semantics ",
                            "url": None,
                        },
                        "questions": {
                            "cacheable": "bool",
                            "volatility": "enum",
                            "sub_category": "str",
                        },
                    },
                },
                "response": {
                    "status": 200,
                    "headers": {"content-type": "application/json"},
                    "latency_ms": 310.4,
                    "body": {"cacheable": True, "volatility": "low", "sub_category": "standards"},
                },
            }
        ],
    )

    loader = JsonlReplayCorpusLoader(tmp_path)

    tavily_hit = loader.find_match("tavily", "search", "sqlite wal mode")
    assert tavily_hit is not None
    assert tavily_hit.status_code == 200
    assert tavily_hit.payload == {"query": "SQLite WAL mode", "results": [{"title": "Raw"}]}
    assert tavily_hit.recorded_at is None

    exa_hit = loader.find_match("exa", "fetch", "https://example.com/Docs/Guide")
    assert exa_hit is not None
    assert exa_hit.payload == {"url": "https://example.com/Docs/Guide", "text": "Guide"}

    brave_err = loader.find_match("brave", "search", "quota test")
    assert brave_err is not None
    assert brave_err.status_code == 402
    assert brave_err.payload == {"error": "quota_exhausted"}

    jev_hit = loader.find_match("systemone-jev", "classify", "rfc 9110 http semantics")
    assert jev_hit is not None
    assert jev_hit.status_code == 200
    assert jev_hit.payload == {"cacheable": True, "volatility": "low", "sub_category": "standards"}


def test_jsonl_loader_fails_open_on_missing_directory_and_corrupt_lines(tmp_path: Path) -> None:
    missing = JsonlReplayCorpusLoader(tmp_path / "does-not-exist")
    assert missing.load_records("tavily", "search") == ()
    assert missing.find_match("tavily", "search", "anything") is None

    # Non-UTF-8 files are skipped cleanly alongside corrupt JSON lines.
    (tmp_path / "binary.jsonl").write_bytes(b"\xff\xfe\x00\x01")
    _write_jsonl(
        tmp_path / "mixed.jsonl",
        [
            "",
            "{not valid json",
            json.dumps(["a", "json", "list"]),
            {"provider": "tavily", "operation": "search", "key": "no status", "payload": {}},
            {"provider": "tavily", "operation": "search", "key": "no payload", "status_code": 200},
            {
                "provider": "tavily",
                "operation": "search",
                "key": "bool status",
                "status_code": True,
                "payload": {},
            },
            {
                "provider": "tavily",
                "operation": "search",
                "key": "   ",
                "status_code": 200,
                "payload": {},
            },
            {"request": {"body": {}}, "response": {"status": 200}},
            {
                "provider": "tavily",
                "operation": "search",
                "key": "valid query",
                "status_code": 200,
                "payload": {"ok": True},
            },
        ],
    )

    loader = JsonlReplayCorpusLoader(tmp_path)
    assert loader.load_records("", "search") == ()
    assert loader.load_records("tavily", "") == ()
    records = loader.load_records("tavily", "search")
    assert len(records) == 1
    assert records[0].key == "valid query"
    assert records[0].payload == {"ok": True}


def test_env_resolution_precedence_for_mock_data_and_recordings_dir(
    tmp_path: Path, monkeypatch
) -> None:
    default_dir = tmp_path / "checked-in-recordings"
    default_dir.mkdir()

    # Default mock data dir points to <repo>/.local-data in a source checkout.
    assert default_mock_data_dir().name == ".local-data"
    assert resolve_mock_data_dir({}) == default_mock_data_dir()

    # Empty POLYWEB_MOCK_DATA_DIR/provider-recordings falls back to default_dir.
    mock_data = tmp_path / "local-data"
    local_recordings = mock_data / "provider-recordings"
    local_recordings.mkdir(parents=True)
    env = {"POLYWEB_MOCK_DATA_DIR": str(mock_data)}
    assert resolve_mock_data_dir(env) == mock_data
    assert resolve_recordings_dir(default_dir, env) == default_dir

    # Non-empty <POLYWEB_MOCK_DATA_DIR>/provider-recordings wins over default_dir.
    (local_recordings / "tavily").mkdir()
    (local_recordings / "tavily" / "search.json").write_text("{}", encoding="utf-8")
    assert resolve_recordings_dir(default_dir, env) == local_recordings

    # Explicit POLYWEB_RECORDINGS_DIR wins over both mock-data dir and default_dir.
    explicit = tmp_path / "explicit-recordings"
    assert (
        resolve_recordings_dir(
            default_dir,
            {"POLYWEB_MOCK_DATA_DIR": str(mock_data), "POLYWEB_RECORDINGS_DIR": str(explicit)},
        )
        == explicit
    )
    # Whitespace-only POLYWEB_RECORDINGS_DIR is treated as unset.
    assert (
        resolve_recordings_dir(
            default_dir,
            {"POLYWEB_MOCK_DATA_DIR": str(mock_data), "POLYWEB_RECORDINGS_DIR": "   "},
        )
        == local_recordings
    )

    # Default loader picks up POLYWEB_MOCK_DATA_DIR from process environment.
    _write_jsonl(
        mock_data / "env.jsonl",
        [
            {
                "provider": "tavily",
                "operation": "search",
                "key": "env check",
                "status_code": 200,
                "payload": {"source": "env"},
            }
        ],
    )
    monkeypatch.setenv("POLYWEB_MOCK_DATA_DIR", str(mock_data))
    env_loader = JsonlReplayCorpusLoader()
    assert env_loader.data_dir == mock_data
    hit = env_loader.find_match("tavily", "search", "ENV CHECK")
    assert hit is not None and hit.payload == {"source": "env"}


def test_normalize_corpus_key_distinguishes_urls_from_queries() -> None:
    assert normalize_corpus_key("search", "  Hello   WORLD ") == "hello world"
    assert (
        normalize_corpus_key("fetch", " HTTPS://Example.COM/CasePath?A=1 ")
        == "https://example.com/CasePath?A=1"
    )
    assert (
        normalize_corpus_key("classify", " HTTP://Docs.Example.ORG/Api/V2 ")
        == "http://docs.example.org/Api/V2"
    )
    assert normalize_corpus_key("classify", "  Weather  Tokyo ") == "weather tokyo"
    assert normalize_corpus_key("search", "   ") == ""
