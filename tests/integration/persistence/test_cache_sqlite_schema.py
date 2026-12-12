"""Integration tests for the sibling WAL cache SQLite schema and CLI init."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from polyweb.persistence.cache import CACHE_SCHEMA_VERSION, ensure_cache_database
from polyweb.persistence.cache.sqlite_schema import _init_cache_schema_on_connection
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

        # CHECK (entry_version >= 1) rejects non-positive versions on both tables.
        for bad_version in (0, -1):
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO exact_search_cache ("
                    "cache_key, scope, project_id, account_id, operation, provider, "
                    "normalized_query, raw_query, context_hash, cached_limit, "
                    "payload_blob, payload_bytes, entry_version, "
                    "created_at, expires_at, last_accessed_at"
                    ") VALUES (?, 'account:a1', 'p1', 'a1', 'search', 'exa', "
                    "'q', 'q', 'ctx', 5, X'7B7D', 2, ?, 1000, 2000, 1000)",
                    (f"bad-exact-{bad_version}", bad_version),
                )
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO semantic_vectors ("
                    "entry_id, exact_key, scope, context_hash, embedding_fingerprint, "
                    "normalized_query, raw_query, entry_version, "
                    "created_at, expires_at, dimensions, vector_f32"
                    ") VALUES (?, 'k1', 'account:a1', 'ctx', 'fp1', "
                    "'q', 'q', ?, 1000, 2000, 2, X'0000803F00000000')",
                    (f"bad-vec-{bad_version}", bad_version),
                )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE semantic_vectors SET entry_version = 0 WHERE entry_id = 'v1'")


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

    for bad_version in ("0", "-1", "not-a-number"):
        with sqlite3.connect(cache_path) as conn:
            conn.execute(
                "UPDATE cache_meta SET value = ? WHERE key = 'schema_version'",
                (bad_version,),
            )
            conn.commit()

        with pytest.raises(ValueError, match="Invalid cache schema_version"):
            ensure_cache_database(cache_path)

        with sqlite3.connect(cache_path) as conn:
            assert conn.execute(
                "SELECT value FROM cache_meta WHERE key = 'schema_version'"
            ).fetchone() == (bad_version,)


def test_ensure_cache_database_rejects_future_v2_db_before_any_ddl_mutation(
    tmp_path: Path,
) -> None:
    v2_db = tmp_path / "future-v2-cache.db"
    with sqlite3.connect(v2_db) as conn:
        conn.execute("CREATE TABLE cache_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO cache_meta (key, value) VALUES ('schema_version', ?)",
            (str(CACHE_SCHEMA_VERSION + 1),),
        )
        conn.execute("CREATE TABLE exact_search_cache_v2 (cache_key TEXT PRIMARY KEY)")
        conn.commit()

    digest_before = hashlib.sha256(v2_db.read_bytes()).hexdigest()

    with pytest.raises(ValueError, match="newer than supported"):
        ensure_cache_database(v2_db)

    assert hashlib.sha256(v2_db.read_bytes()).hexdigest() == digest_before
    assert not (tmp_path / "future-v2-cache.db-wal").exists()
    with sqlite3.connect(v2_db) as conn:
        tables = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        indexes = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
            if not str(row[0]).startswith("sqlite_")
        }
        assert tables == {"cache_meta", "exact_search_cache_v2"}
        assert indexes == set()


def test_ensure_cache_database_rejects_v2_schema_missing_indexed_column_with_version_error(
    tmp_path: Path,
) -> None:
    v2_db = tmp_path / "v2-no-scope.db"
    with sqlite3.connect(v2_db) as conn:
        conn.execute("CREATE TABLE cache_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "INSERT INTO cache_meta (key, value) VALUES ('schema_version', ?)",
            (str(CACHE_SCHEMA_VERSION + 1),),
        )
        conn.execute("CREATE TABLE exact_search_cache (cache_key TEXT PRIMARY KEY)")
        conn.commit()

    with pytest.raises(ValueError, match="newer than supported"):
        ensure_cache_database(v2_db)


def test_ensure_cache_database_recovers_cache_meta_without_schema_version_row(
    tmp_path: Path,
) -> None:
    partial_db = tmp_path / "partial-meta.db"
    with sqlite3.connect(partial_db) as conn:
        conn.execute("CREATE TABLE cache_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.commit()

    ensure_cache_database(partial_db)

    with sqlite3.connect(partial_db) as conn:
        assert conn.execute(
            "SELECT value FROM cache_meta WHERE key = 'schema_version'"
        ).fetchone() == (str(CACHE_SCHEMA_VERSION),)


def test_init_cache_schema_sets_busy_timeout_before_wal_switch(tmp_path: Path) -> None:
    db_path = tmp_path / "contended-wal.db"
    with sqlite3.connect(db_path) as setup_conn:
        setup_conn.execute("CREATE TABLE sentinel (id INTEGER PRIMARY KEY)")
        setup_conn.commit()

    lock_acquired = threading.Event()

    def hold_exclusive_lock() -> None:
        locker = sqlite3.connect(db_path, isolation_level=None)
        try:
            locker.execute("BEGIN EXCLUSIVE")
            lock_acquired.set()
            time.sleep(0.12)
            locker.execute("COMMIT")
        finally:
            locker.close()

    holder = threading.Thread(target=hold_exclusive_lock)
    holder.start()
    assert lock_acquired.wait(timeout=5.0)
    try:
        conn = sqlite3.connect(db_path, timeout=0.0)
        try:
            _init_cache_schema_on_connection(conn)
            conn.commit()
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            assert conn.execute("PRAGMA busy_timeout").fetchone() == (5000,)
        finally:
            conn.close()
    finally:
        holder.join(timeout=5.0)


@pytest.mark.parametrize(
    "bad_path",
    [
        pytest.param(Path(":memory:"), id="path-memory"),
        pytest.param(Path(""), id="path-empty"),
        pytest.param(Path("bad\x00.db"), id="path-nul"),
        pytest.param(MagicMock(), id="magicmock"),
        pytest.param(MagicMock(spec=Path), id="magicmock-spec-path"),
        pytest.param(Path("file:/tmp/foo.db?mode=rwc"), id="path-file-uri"),
        pytest.param("file:/tmp/foo.db?mode=rwc", id="str-file-uri"),
        pytest.param("~", id="str-tilde"),
        pytest.param(Path("~"), id="path-tilde"),
        pytest.param("foo.db-wal", id="str-wal"),
        pytest.param("foo.db-shm", id="str-shm"),
        pytest.param("FOO.DB-WAL", id="str-wal-upper"),
        pytest.param("dir/ ", id="trailing-slash-space"),
        pytest.param("dir/.", id="trailing-dot"),
        pytest.param("dir/..", id="trailing-dotdot"),
    ],
)
def test_ensure_cache_database_rejects_invalid_paths_without_creating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_path: object
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ValueError, match="valid filesystem path"):
        ensure_cache_database(bad_path)  # type: ignore[arg-type]

    assert list(tmp_path.iterdir()) == []


def test_ensure_cache_database_strips_expands_tilde_and_rejects_cwd_traps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("HOME", str(home))

    spaced = ensure_cache_database(Path(f"  {tmp_path}/spaced/cache.db  "))
    assert spaced == tmp_path / "spaced" / "cache.db"
    assert spaced.is_file()

    expanded = ensure_cache_database(Path("~/sub/cache.db"))
    assert expanded == home / "sub" / "cache.db"
    assert expanded.is_file()

    for trap in (
        f"{tmp_path}/ ",
        Path(f"{tmp_path}/ "),
        f"{tmp_path}/.",
        f"{tmp_path}/..",
        f"{tmp_path}/foo.db-wal",
        f"{tmp_path}/foo.db-shm",
        "~",
    ):
        with pytest.raises(ValueError, match="valid filesystem path"):
            ensure_cache_database(trap)  # type: ignore[arg-type]

    assert list(cwd.iterdir()) == []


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


@pytest.mark.parametrize(
    "scenario",
    [
        "existing-dir",
        "existing-dir-trailing-slash",
        "future-schema-version",
        "corrupt-cache-file",
        "invalid-cache-enabled",
        "parent-is-file-oserror",
    ],
)
def test_polyweb_db_upgrade_reports_cache_errors_cleanly_without_traceback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("POLYWEB_DB", raising=False)
    monkeypatch.delenv("POLYWEB_CACHE_DB", raising=False)
    monkeypatch.setenv("POLYWEB_CACHE_ENABLED", "true")
    main_db = tmp_path / "app.db"
    sibling_cache = tmp_path / "app-cache.db"

    if scenario == "existing-dir":
        bad_dir = tmp_path / "cache-dir"
        bad_dir.mkdir()
        monkeypatch.setenv("POLYWEB_CACHE_DB", str(bad_dir))
    elif scenario == "existing-dir-trailing-slash":
        bad_dir = tmp_path / "cache-dir-slash"
        bad_dir.mkdir()
        monkeypatch.setenv("POLYWEB_CACHE_DB", f"{bad_dir}/")
    elif scenario == "future-schema-version":
        with sqlite3.connect(sibling_cache) as conn:
            conn.execute("CREATE TABLE cache_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute(
                "INSERT INTO cache_meta (key, value) VALUES ('schema_version', ?)",
                (str(CACHE_SCHEMA_VERSION + 1),),
            )
            conn.commit()
    elif scenario == "corrupt-cache-file":
        sibling_cache.write_bytes(b"not a valid sqlite database payload")
    elif scenario == "invalid-cache-enabled":
        monkeypatch.setenv("POLYWEB_CACHE_ENABLED", "maybe")
    elif scenario == "parent-is-file-oserror":
        blocker = tmp_path / "regular-file"
        blocker.write_text("blocker", encoding="utf-8")
        monkeypatch.setenv("POLYWEB_CACHE_DB", str(blocker / "cache.db"))

    exit_code = _run(["--database", str(main_db), "upgrade"])

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Cache DB initialization failed:" in captured.err
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err
