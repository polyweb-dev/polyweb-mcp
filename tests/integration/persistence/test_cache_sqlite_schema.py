"""Integration tests for the sibling WAL cache SQLite schema and CLI init."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from polyweb.persistence.cache import CACHE_SCHEMA_VERSION, ensure_cache_database
from polyweb.persistence.database_cli import _init_cache_if_enabled, _run

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "cache_meta",
        "exact_search_cache",
        "exact_search_fts",
        "document_fetch_cache",
        "semantic_vectors",
        "cache_events",
    }
)

EXPECTED_INDEXES: frozenset[str] = frozenset(
    {
        "idx_exact_scope_exp",
        "idx_exact_project_cat",
        "idx_exact_account_cat",
        "idx_exact_context",
        "idx_exact_evict",
        "idx_exact_expires",
        "idx_doc_scope_exp",
        "idx_doc_project_cat",
        "idx_doc_url",
        "idx_doc_evict",
        "idx_doc_expires",
        "idx_semvec_lookup",
        "idx_semvec_exact",
        "idx_semvec_expires",
        "idx_cache_events_proj_time",
        "idx_cache_events_acct_time",
        "idx_cache_events_observed",
    }
)


def _column_info(conn: sqlite3.Connection, table: str) -> dict[str, tuple[str, int, str | None]]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {str(row[1]): (str(row[2]), int(row[3]), row[4]) for row in rows}


def test_ensure_cache_database_creates_wal_schema_fts5_and_indexes(tmp_path: Path) -> None:
    cache_path = tmp_path / "nested dir" / "polyweb-cache.db"

    returned = ensure_cache_database(cache_path)

    assert returned == cache_path
    assert cache_path.is_file()

    with sqlite3.connect(cache_path) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal_mode).lower() == "wal"

        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            if not str(row[0]).startswith("sqlite_")
            and not str(row[0]).startswith("exact_search_fts_")
        }
        assert tables >= EXPECTED_TABLES

        indexes = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
            if not str(row[0]).startswith("sqlite_")
        }
        assert indexes >= EXPECTED_INDEXES

        version_row = conn.execute(
            "SELECT value FROM cache_meta WHERE key = 'schema_version'"
        ).fetchone()
        assert version_row == (str(CACHE_SCHEMA_VERSION),)

        # Verify FTS5 virtual table supports Porter-stemmed BM25 matching.
        conn.execute(
            "INSERT INTO exact_search_fts (cache_key, scope, context_hash, normalized_query) "
            "VALUES (?, ?, ?, ?)",
            ("k1", "account:a1", "ctx1", "python sqlite caching tutorial"),
        )
        matched = conn.execute(
            "SELECT cache_key, bm25(exact_search_fts) FROM exact_search_fts "
            "WHERE exact_search_fts MATCH ?",
            ("cached",),
        ).fetchall()
        assert len(matched) == 1
        assert matched[0][0] == "k1"


def test_entry_version_column_exists_and_supports_monotonic_cas(tmp_path: Path) -> None:
    cache_path = ensure_cache_database(tmp_path / "cas-cache.db")

    with sqlite3.connect(cache_path) as conn:
        for table in ("exact_search_cache", "semantic_vectors"):
            cols = _column_info(conn, table)
            assert "entry_version" in cols
            col_type, notnull, default_value = cols["entry_version"]
            assert col_type.upper() == "INTEGER"
            assert notnull == 1
            assert str(default_value) == "1"

        conn.execute(
            "INSERT INTO exact_search_cache ("
            "cache_key, scope, project_id, account_id, operation, provider, "
            "normalized_query, raw_query, context_hash, cached_limit, "
            "payload_blob, payload_bytes, created_at, expires_at, last_accessed_at"
            ") VALUES ('k1', 'account:a1', 'p1', 'a1', 'search', 'exa', "
            "'q', 'q', 'ctx', 5, X'7B7D', 2, 1000, 2000, 1000)"
        )
        conn.execute(
            "INSERT INTO semantic_vectors ("
            "entry_id, exact_key, scope, context_hash, embedding_fingerprint, "
            "normalized_query, raw_query, created_at, expires_at, dimensions, vector_f32"
            ") VALUES ('v1', 'k1', 'account:a1', 'ctx', 'fp1', "
            "'q', 'q', 1000, 2000, 2, X'0000803F00000000')"
        )
        assert conn.execute(
            "SELECT entry_version FROM exact_search_cache WHERE cache_key = 'k1'"
        ).fetchone() == (1,)
        assert conn.execute(
            "SELECT entry_version FROM semantic_vectors WHERE entry_id = 'v1'"
        ).fetchone() == (1,)

        # Same-second update increments entry_version so stale CAS predicate misses.
        conn.execute(
            "UPDATE exact_search_cache SET entry_version = entry_version + 1 "
            "WHERE cache_key = 'k1' AND entry_version = 1"
        )
        stale_delete = conn.execute(
            "DELETE FROM exact_search_cache WHERE cache_key = 'k1' AND entry_version = 1"
        )
        assert stale_delete.rowcount == 0
        current_delete = conn.execute(
            "DELETE FROM exact_search_cache WHERE cache_key = 'k1' AND entry_version = 2"
        )
        assert current_delete.rowcount == 1


def test_ensure_cache_database_is_idempotent_and_preserves_rows(tmp_path: Path) -> None:
    cache_path = ensure_cache_database(tmp_path / "idempotent-cache.db")
    with sqlite3.connect(cache_path) as conn:
        conn.execute(
            "INSERT INTO cache_events ("
            "project_id, account_id, operation, tier, hit, lookup_ms, observed_at"
            ") VALUES ('p1', 'a1', 'search', 'exact', 1, 1.25, 1700000000)"
        )
        conn.commit()

    ensure_cache_database(cache_path)

    with sqlite3.connect(cache_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM cache_events").fetchone() == (1,)
        assert conn.execute(
            "SELECT value FROM cache_meta WHERE key = 'schema_version'"
        ).fetchone() == (str(CACHE_SCHEMA_VERSION),)


def test_ensure_cache_database_rejects_newer_or_corrupt_schema_version(tmp_path: Path) -> None:
    cache_path = ensure_cache_database(tmp_path / "future-cache.db")
    with sqlite3.connect(cache_path) as conn:
        conn.execute(
            "UPDATE cache_meta SET value = ? WHERE key = 'schema_version'",
            (str(CACHE_SCHEMA_VERSION + 1),),
        )
        conn.commit()

    with pytest.raises(ValueError, match="newer than supported"):
        ensure_cache_database(cache_path)

    with sqlite3.connect(cache_path) as conn:
        conn.execute("UPDATE cache_meta SET value = 'not-a-number' WHERE key = 'schema_version'")
        conn.commit()

    with pytest.raises(ValueError, match="Invalid cache schema_version"):
        ensure_cache_database(cache_path)


@pytest.mark.parametrize(
    "bad_path",
    [
        pytest.param(Path(":memory:"), id="path-memory"),
        pytest.param(Path(""), id="path-empty"),
        pytest.param(Path("bad\x00.db"), id="path-nul"),
        pytest.param(MagicMock(), id="magicmock"),
        pytest.param(MagicMock(spec=Path), id="magicmock-spec-path"),
    ],
)
def test_ensure_cache_database_rejects_invalid_paths_without_creating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_path: object
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ValueError, match="valid filesystem path"):
        ensure_cache_database(bad_path)  # type: ignore[arg-type]

    assert list(tmp_path.iterdir()) == []


def test_ensure_cache_database_rejects_existing_directory(tmp_path: Path) -> None:
    existing_dir = tmp_path / "a-dir"
    existing_dir.mkdir()

    with pytest.raises(ValueError, match="directory"):
        ensure_cache_database(existing_dir)


def test_polyweb_db_upgrade_initializes_sibling_cache_db_when_enabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLYWEB_DB", raising=False)
    monkeypatch.delenv("POLYWEB_CACHE_DB", raising=False)
    monkeypatch.setenv("POLYWEB_CACHE_ENABLED", "true")
    main_db = tmp_path / "app.db"
    expected_cache = tmp_path / "app-cache.db"

    assert _run(["--database", str(main_db), "upgrade"]) == 0
    out = capsys.readouterr().out
    assert f"Cache DB: {expected_cache}" in out
    assert expected_cache.is_file()

    # Main DB remains untouched by cache tables; sibling DB has full cache schema.
    with sqlite3.connect(main_db) as main_conn:
        main_tables = {
            str(row[0])
            for row in main_conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert EXPECTED_TABLES.isdisjoint(main_tables)

    with sqlite3.connect(expected_cache) as cache_conn:
        assert str(cache_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert cache_conn.execute(
            "SELECT value FROM cache_meta WHERE key = 'schema_version'"
        ).fetchone() == (str(CACHE_SCHEMA_VERSION),)

    # Second upgrade is idempotent.
    assert _run(["--database", str(main_db), "upgrade"]) == 0


def test_polyweb_db_upgrade_honors_explicit_cache_db_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLYWEB_DB", raising=False)
    monkeypatch.setenv("POLYWEB_CACHE_ENABLED", "true")
    custom_cache = tmp_path / "custom" / "explicit-cache.db"
    monkeypatch.setenv("POLYWEB_CACHE_DB", str(custom_cache))
    main_db = tmp_path / "app.db"

    assert _run(["--database", str(main_db), "upgrade"]) == 0
    out = capsys.readouterr().out
    assert f"Cache DB: {custom_cache}" in out
    assert custom_cache.is_file()
    assert not (tmp_path / "app-cache.db").exists()


def test_polyweb_db_upgrade_skips_cache_db_when_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLYWEB_DB", raising=False)
    monkeypatch.delenv("POLYWEB_CACHE_DB", raising=False)
    monkeypatch.setenv("POLYWEB_CACHE_ENABLED", "false")
    main_db = tmp_path / "disabled.db"

    assert _run(["--database", str(main_db), "upgrade"]) == 0
    out = capsys.readouterr().out
    assert "Cache DB: skipped" in out
    assert main_db.is_file()
    assert not (tmp_path / "disabled-cache.db").exists()


def test_polyweb_db_upgrade_skips_cache_db_when_memory_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLYWEB_DB", raising=False)
    monkeypatch.setenv("POLYWEB_CACHE_ENABLED", "true")
    monkeypatch.setenv("POLYWEB_CACHE_DB", ":memory:")
    main_db = tmp_path / "mem-cache.db"

    assert _run(["--database", str(main_db), "upgrade"]) == 0
    out = capsys.readouterr().out
    assert "Cache DB: skipped" in out
    assert not (tmp_path / "mem-cache-cache.db").exists()
    assert not (tmp_path / ":memory:-cache.db").exists()

    monkeypatch.delenv("POLYWEB_CACHE_DB", raising=False)
    _init_cache_if_enabled(Path(":memory:"))
    skipped_out = capsys.readouterr().out
    assert "Cache DB: skipped" in skipped_out
    assert not (tmp_path / ":memory:-cache.db").exists()
