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
                    "url": "https://openrouter.ai/api/alpha/decisions",
                    "headers": {"content-type": "application/json"},
                    "body": {
                        "model": "typesafe/jev-1.14",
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
                    "body": {
                        "id": "dec-synthetic-001",
                        "provider": "openrouter",
                        "model": "typesafe/jev-1.14",
                        "answers": {
                            "cacheable": True,
                            "volatility": "low",
                            "sub_category": "standards",
                        },
                        "usage": {"prompt_tokens": 42, "completion_tokens": 18, "total_tokens": 60},
                    },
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
    assert jev_hit.payload == {
        "id": "dec-synthetic-001",
        "provider": "openrouter",
        "model": "typesafe/jev-1.14",
        "answers": {"cacheable": True, "volatility": "low", "sub_category": "standards"},
        "usage": {"prompt_tokens": 42, "completion_tokens": 18, "total_tokens": 60},
    }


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


def test_malformed_ipv6_urls_fail_open_in_key_normalization_jsonl_and_find_match(
    tmp_path: Path,
) -> None:
    assert normalize_corpus_key("search", "  http://[bad  ") == "http://[bad"
    assert normalize_corpus_key("fetch", "  http://[invalid ") == "http://[invalid"
    assert normalize_corpus_key("classify", " https://a]b/foo ") == "https://a]b/foo"

    _write_jsonl(
        tmp_path / "malformed_urls.jsonl",
        [
            {
                "provider": "tavily",
                "operation": "search",
                "key": "http://[bad",
                "status_code": 200,
                "payload": {"kind": "bad-search"},
            },
            {
                "provider": "tavily",
                "operation": "search",
                "key": "healthy query",
                "status_code": 200,
                "payload": {"kind": "healthy"},
            },
            {
                "provider": "tavily",
                "operation": "fetch",
                "url": "http://[invalid",
                "status_code": 200,
                "payload": {"kind": "bad-fetch"},
            },
        ],
    )

    loader = JsonlReplayCorpusLoader(tmp_path)
    search_records = loader.load_records("tavily", "search")
    assert [r.key for r in search_records] == ["http://[bad", "healthy query"]
    bad_search = loader.find_match("tavily", "search", "HTTP://[BAD")
    assert bad_search is not None and bad_search.payload == {"kind": "bad-search"}
    assert loader.find_match("tavily", "search", "http://[:::1") is None

    bad_fetch = loader.find_match("tavily", "fetch", "http://[invalid")
    assert bad_fetch is not None and bad_fetch.payload == {"kind": "bad-fetch"}
    assert loader.find_match("tavily", "fetch", "https://a]b/foo") is None


def test_jsonl_loader_ignores_symlinks_escaping_data_dir_and_broken_symlinks(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    _write_jsonl(
        outside / "secret.jsonl",
        [
            {
                "provider": "tavily",
                "operation": "search",
                "key": "escaped secret",
                "status_code": 200,
                "payload": {"secret": True},
            }
        ],
    )

    data_dir = tmp_path / "corpus"
    _write_jsonl(
        data_dir / "inside.jsonl",
        [
            {
                "provider": "tavily",
                "operation": "search",
                "key": "inside record",
                "status_code": 200,
                "payload": {"inside": True},
            }
        ],
    )
    (data_dir / "escape.jsonl").symlink_to(outside / "secret.jsonl")
    (data_dir / "broken.jsonl").symlink_to(tmp_path / "does-not-exist.jsonl")
    (data_dir / "loop.jsonl").symlink_to(data_dir / "loop.jsonl")

    loader = JsonlReplayCorpusLoader(data_dir)
    records = loader.load_records("tavily", "search")
    assert [r.key for r in records] == ["inside record"]
    assert loader.find_match("tavily", "search", "escaped secret") is None

    # Legitimate symlinked data_dir root (e.g., shared .local-data across worktrees) still works,
    # while external symlinks inside it remain blocked.
    linked_root = tmp_path / "shared-local-data"
    linked_root.symlink_to(data_dir)
    linked_loader = JsonlReplayCorpusLoader(linked_root)
    assert [r.key for r in linked_loader.load_records("tavily", "search")] == ["inside record"]
    assert linked_loader.find_match("tavily", "search", "escaped secret") is None


def test_jsonl_loader_parses_jev_rows_with_explicit_provider_and_operation(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / "jev_explicit.jsonl",
        [
            {
                "provider": "openrouter",
                "operation": "decisions",
                "recorded_at": "2026-12-11T12:00:00Z",
                "request": {
                    "method": "POST",
                    "url": "https://openrouter.ai/api/alpha/decisions",
                    "body": {
                        "model": "typesafe/jev-1.14",
                        "state": {"operation": "search", "query": "  DNS   TTL  ", "url": None},
                    },
                },
                "response": {
                    "status": 200,
                    "body": {
                        "id": "dec-explicit-1",
                        "provider": "openrouter",
                        "model": "typesafe/jev-1.14",
                        "answers": {"cacheable": True, "volatility": "medium"},
                    },
                },
            }
        ],
    )

    loader = JsonlReplayCorpusLoader(tmp_path)
    records = loader.load_records("openrouter", "decisions")
    assert len(records) == 1
    assert records[0].provider == "openrouter"
    assert records[0].operation == "decisions"
    assert records[0].key == "dns ttl"
    assert records[0].status_code == 200
    assert records[0].recorded_at == "2026-12-11T12:00:00Z"
    assert loader.find_match("openrouter", "decisions", "dns ttl") == records[0]


def test_jsonl_loader_falls_back_when_status_code_is_explicitly_null(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / "null_status.jsonl",
        [
            {
                "provider": "tavily",
                "operation": "search",
                "query": "capture fallback",
                "status_code": None,
                "http_captures": [{"status_code": 200, "raw_body": {"source": "capture"}}],
            },
            {
                "provider": "tavily",
                "operation": "search",
                "key": "status field fallback",
                "status_code": None,
                "status": 201,
                "payload": {"source": "status-field"},
            },
            {
                "provider": "tavily",
                "operation": "search",
                "query": "error fallback",
                "status_code": None,
                "status": 503,
                "error": "upstream_unavailable",
            },
        ],
    )

    loader = JsonlReplayCorpusLoader(tmp_path)
    capture_hit = loader.find_match("tavily", "search", "capture fallback")
    assert capture_hit is not None
    assert capture_hit.status_code == 200
    assert capture_hit.payload == {"source": "capture"}

    status_hit = loader.find_match("tavily", "search", "status field fallback")
    assert status_hit is not None
    assert status_hit.status_code == 201
    assert status_hit.payload == {"source": "status-field"}

    error_hit = loader.find_match("tavily", "search", "error fallback")
    assert error_hit is not None
    assert error_hit.status_code == 503
    assert error_hit.payload == {"error": "upstream_unavailable"}


def test_resolve_recordings_dir_ignores_empty_subdirs_dotfiles_and_supports_per_provider_override(
    tmp_path: Path,
) -> None:
    default_dir = tmp_path / "checked-in"
    (default_dir / "tavily").mkdir(parents=True)
    (default_dir / "tavily" / "default.json").write_text("{}", encoding="utf-8")
    (default_dir / "exa").mkdir(parents=True)
    (default_dir / "exa" / "default.json").write_text("{}", encoding="utf-8")

    mock_data = tmp_path / "local-data"
    local_recordings = mock_data / "provider-recordings"
    local_recordings.mkdir(parents=True)
    env = {"POLYWEB_MOCK_DATA_DIR": str(mock_data)}

    # Dotfiles alone do not trigger a local override.
    (local_recordings / ".gitkeep").write_text("", encoding="utf-8")
    assert resolve_recordings_dir(default_dir, env) == default_dir
    assert resolve_recordings_dir(default_dir, env, provider="tavily") == default_dir / "tavily"

    # Empty provider subdirectories or dotfiles inside them do not trigger a local override.
    (local_recordings / "tavily").mkdir()
    (local_recordings / "tavily" / ".DS_Store").write_text("", encoding="utf-8")
    assert resolve_recordings_dir(default_dir, env) == default_dir
    assert resolve_recordings_dir(default_dir, env, provider="tavily") == default_dir / "tavily"
    assert resolve_recordings_dir(default_dir, env, provider="exa") == default_dir / "exa"

    # A single-provider override only overrides that provider; other providers stay on default_dir.
    (local_recordings / "tavily" / "override.json").write_text("{}", encoding="utf-8")
    assert (
        resolve_recordings_dir(default_dir, env, provider="tavily") == local_recordings / "tavily"
    )
    assert resolve_recordings_dir(default_dir, env, provider="exa") == default_dir / "exa"

    # Explicit POLYWEB_RECORDINGS_DIR overrides both root and per-provider resolution.
    explicit = tmp_path / "explicit"
    explicit_env = {**env, "POLYWEB_RECORDINGS_DIR": str(explicit)}
    assert resolve_recordings_dir(default_dir, explicit_env, provider="exa") == explicit / "exa"


def test_find_match_streams_and_exits_early_before_opening_later_files(
    tmp_path: Path, monkeypatch
) -> None:
    first = tmp_path / "01_first.jsonl"
    second = tmp_path / "02_second.jsonl"
    _write_jsonl(
        first,
        [
            {
                "provider": "tavily",
                "operation": "search",
                "key": "early hit",
                "status_code": 200,
                "payload": {"file": 1},
            },
            {
                "provider": "tavily",
                "operation": "search",
                "key": "second line",
                "status_code": 200,
                "payload": {"file": 1, "line": 2},
            },
        ],
    )
    _write_jsonl(
        second,
        [
            {
                "provider": "tavily",
                "operation": "search",
                "key": "later file",
                "status_code": 200,
                "payload": {"file": 2},
            }
        ],
    )

    opened: list[Path] = []
    tracked = {first.resolve(), second.resolve()}
    real_open = Path.open

    def tracking_open(self: Path, *args: object, **kwargs: object):
        resolved = self.resolve()
        if resolved in tracked:
            opened.append(resolved)
        return real_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", tracking_open)

    loader = JsonlReplayCorpusLoader(tmp_path)
    hit = loader.find_match("tavily", "search", "early hit")
    assert hit is not None and hit.payload == {"file": 1}
    assert opened == [first.resolve()]

    all_records = loader.load_records("tavily", "search")
    assert len(all_records) == 3
    assert second.resolve() in opened


def test_jsonl_loader_supports_openrouter_embeddings_and_rerank_schemas(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / "openrouter_v1.jsonl",
        [
            {
                "provider": "openrouter",
                "operation": "embeddings",
                "key": "baai/bge-m3|512|polyweb cache health probe",
                "request": {
                    "method": "POST",
                    "url": "https://openrouter.ai/api/v1/embeddings",
                    "body": {
                        "model": "baai/bge-m3",
                        "input": ["polyweb cache health probe"],
                        "dimensions": 512,
                    },
                },
                "response": {
                    "status": 200,
                    "body": {"object": "list", "data": [{"index": 0, "embedding": [1.0, 0.0]}]},
                },
            },
            {
                "provider": "openrouter",
                "operation": "embeddings",
                "request": {
                    "method": "POST",
                    "url": "https://openrouter.ai/api/v1/embeddings",
                    "body": {"model": "baai/bge-m3", "input": "  fallback key from input  "},
                },
                "response": {
                    "status": 200,
                    "body": {"object": "list", "data": [{"index": 0, "embedding": [0.0, 1.0]}]},
                },
            },
            {
                "provider": "openrouter",
                "operation": "rerank",
                "request": {
                    "method": "POST",
                    "url": "https://openrouter.ai/api/v1/rerank",
                    "body": {
                        "model": "mongodb/rerank-3-lite",
                        "query": "  what is RRF  ",
                        "documents": ["a"],
                    },
                },
                "response": {
                    "status": 200,
                    "body": {"results": [{"index": 0, "relevance_score": 0.88}]},
                },
            },
        ],
    )
    loader = JsonlReplayCorpusLoader(tmp_path)
    emb_explicit = loader.find_match(
        "openrouter", "embeddings", "baai/bge-m3|512|polyweb cache health probe"
    )
    assert emb_explicit is not None and emb_explicit.status_code == 200
    assert emb_explicit.payload["data"][0]["embedding"] == [1.0, 0.0]

    emb_derived = loader.find_match("openrouter", "embeddings", "fallback key from input")
    assert emb_derived is not None and emb_derived.payload["data"][0]["embedding"] == [0.0, 1.0]

    rr_derived = loader.find_match("openrouter", "rerank", "what is rrf")
    assert rr_derived is not None and rr_derived.payload["results"][0]["relevance_score"] == 0.88
