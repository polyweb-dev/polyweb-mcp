"""Unit tests for pure enterprise storage config-merge, origin, restart, and validation helpers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from pydantic import SecretStr, ValidationError

from polyweb.models import cache as cm
from polyweb.models import settings as sm
from polyweb.models import storage_admin as sa
from polyweb.persistence.storage import SQLiteRepository
from polyweb.services import settings as ss
from polyweb.services import storage_admin_merge as sam


def _fake_repo(
    *,
    dialect: str = "sqlite",
    db_path: Path | None = None,
    engine_url: object = None,
    raise_db_path: bool = False,
) -> SQLiteRepository:
    class _RepoStub:
        def __init__(self) -> None:
            self._engine = SimpleNamespace(dialect=SimpleNamespace(name=dialect), url=engine_url)

        @property
        def database_path(self) -> Path | None:
            if raise_db_path:
                raise ValueError("not sqlite")
            return db_path

    return cast(SQLiteRepository, _RepoStub())


def test_vault_slot_origin_engine_and_otel_repr() -> None:
    assert sam.storage_vault_slot_name("sql_password", 2) == "storage.sql_password.r2"
    with pytest.raises(ValueError, match="unknown storage vault slot"):
        sam.storage_vault_slot_name("unknown", 0)
    with pytest.raises(ValueError, match="vault_revision"):
        sam.storage_vault_slot_name("sql_password", -1)
    with pytest.raises(TypeError, match="vault_revision"):
        sam.storage_vault_slot_name("sql_password", True)

    assert sam.sql_origin(sa.SqlStorageConfig()) == ("sqlite", None, None)
    pg_cfg = sa.SqlStorageConfig(engine="postgresql", host="DB.Example.COM.", database="prod")
    assert sam.sql_origin(pg_cfg) == ("postgresql", "db.example.com", 5432)
    v6_cfg = sa.SqlStorageConfig(engine="postgresql", host="[0:0:0:0:0:0:0:1]", database="prod")
    assert sam.sql_origin(v6_cfg) == ("postgresql", "::1", 5432)

    assert sam.active_sql_engine(_fake_repo(dialect="postgresql")) == "postgresql"
    assert sam.active_sql_engine(_fake_repo(dialect="sqlite")) == "sqlite"

    url_mem = SimpleNamespace(database=":memory:")
    url_file = SimpleNamespace(database="/var/lib/pw.db")
    assert sam.active_sqlite_path(_fake_repo(raise_db_path=True, engine_url=url_mem)) is None
    assert sam.active_sqlite_path(_fake_repo(db_path=Path(":memory:"))) is None
    assert sam.active_sqlite_path(_fake_repo(db_path=Path("file::memory:"))) is None
    pg_path_repo = _fake_repo(dialect="postgresql", db_path=Path("poly"), engine_url=url_file)
    assert sam.active_sqlite_path(pg_path_repo) is None
    assert sam.active_sqlite_path(_fake_repo(raise_db_path=True, engine_url=url_file)) == Path(
        "/var/lib/pw.db"
    )

    pg_url = SimpleNamespace(
        host="PG.Example.COM",
        port=5432,
        database="poly",
        username="admin",
        query={"sslmode": ("require",)},
    )
    pg_live = _fake_repo(dialect="postgresql", engine_url=pg_url)
    pg_default = sam.default_sql_config_from_repo(pg_live)
    assert pg_default.engine == "postgresql" and pg_default.host == "pg.example.com"
    assert pg_default.database == "poly" and pg_default.ssl_mode == "require"
    assert sam.sql_restart_required(pg_live, pg_default) is False
    mem_default = sam.default_sql_config_from_repo(_fake_repo(db_path=Path(":memory:")))
    assert mem_default.engine == "sqlite" and mem_default.ssl_mode == "disable"

    rt = sam.OtelRuntimeConfig(
        config=sa.OtelStorageConfig(),
        api_key="super-secret-otel-key",
        auth_headers={"X-Token": "super-secret-hdr"},
    )
    assert "super-secret-otel-key" not in repr(rt)
    assert "super-secret-hdr" not in repr(rt)


def test_merge_sql_update_ipv6_smuggling_and_dsn_reset() -> None:
    base = sa.SqlStorageConfig()
    upd = sa.SqlStorageUpdate(
        dsn=SecretStr("postgresql://u:pw1@db.example.com:5432/poly?sslmode=require"),
        pool_size=25,
        connect_timeout_seconds=15,
    )
    merged, pw = sam.merge_sql_update(base, upd, allow_private=False)
    assert (merged.engine, merged.host, merged.port, merged.database, merged.ssl_mode) == (
        "postgresql",
        "db.example.com",
        5432,
        "poly",
        "require",
    )
    assert (merged.pool_size, merged.connect_timeout_seconds, pw) == (25, 15, "pw1")

    replaced, pw2 = sam.merge_sql_update(
        merged,
        sa.SqlStorageUpdate(dsn=SecretStr("postgresql://new.example.com/fresh")),
        allow_private=False,
    )
    assert replaced.host == "new.example.com"
    assert replaced.database == "fresh"
    assert replaced.username is None
    assert replaced.ssl_mode == "prefer"
    assert pw2 is None

    v6_local, _ = sam.merge_sql_update(
        base,
        sa.SqlStorageUpdate(engine="postgresql", host="[::1]", database="app"),
        allow_private=True,
    )
    assert v6_local.host == "::1"
    with pytest.raises(ss.SettingsValidationError, match="private"):
        sam.merge_sql_update(
            base,
            sa.SqlStorageUpdate(engine="postgresql", host="::1", database="app"),
            allow_private=False,
        )
    v6_pub, _ = sam.merge_sql_update(
        base,
        sa.SqlStorageUpdate(engine="postgresql", host="2001:4860:4860::8888", database="app"),
        allow_private=False,
    )
    assert v6_pub.host == "2001:4860:4860::8888"

    for bad_host in (
        "db.example.com/evil",
        "user@db.example.com",
        "db.example.com?q=1",
        "db.example.com#frag",
        "db.example.com%2f",
        "db.example.com\\evil",
        "db.example.com:5432",
    ):
        with pytest.raises(ss.SettingsValidationError, match="invalid characters"):
            sam.normalize_sql_host(bad_host)

    with pytest.raises(ss.SettingsValidationError, match="does not match"):
        sam.merge_sql_update(
            base,
            sa.SqlStorageUpdate(engine="sqlite", dsn=SecretStr("postgresql://u:p@db.io/app")),
            allow_private=True,
        )
    with pytest.raises(ValidationError):
        sa.SqlStorageUpdate(
            dsn=SecretStr("postgresql://u:p@db.example.com/app"), clear_password=True
        )
    with pytest.raises(ss.SettingsValidationError, match="requires host and database"):
        sam.merge_sql_update(base, sa.SqlStorageUpdate(engine="postgresql"), allow_private=True)
    with pytest.raises(ss.SettingsValidationError, match="requires host and database"):
        sam.merge_sql_update(
            base,
            sa.SqlStorageUpdate(engine="postgresql", host="db.example.com"),
            allow_private=False,
        )
    with pytest.raises(ValidationError):
        sa.SqlStorageUpdate(dsn=SecretStr("bad-dsn"))

    back_sqlite, sq_pw = sam.merge_sql_update(
        merged, sa.SqlStorageUpdate(engine="sqlite", database="local.db"), allow_private=False
    )
    assert back_sqlite.engine == "sqlite" and back_sqlite.host is None and sq_pw is None
    kept_pg, _ = sam.merge_sql_update(
        merged, sa.SqlStorageUpdate(pool_size=30), allow_private=False
    )
    assert kept_pg.engine == "postgresql" and kept_pg.pool_size == 30
    with pytest.raises(ValidationError):
        sa.SqlStorageUpdate(password=SecretStr("pw"), clear_password=True)


def test_sql_restart_required_full_connection_identity() -> None:
    sqlite_repo = _fake_repo(db_path=Path("/tmp/active.db"))
    same_sqlite = sa.SqlStorageConfig(engine="sqlite", database="/tmp/active.db")
    other_sqlite = sa.SqlStorageConfig(engine="sqlite", database="/tmp/other.db")
    assert sam.sql_restart_required(sqlite_repo, same_sqlite) is False
    assert sam.sql_restart_required(sqlite_repo, other_sqlite) is True

    mem_repo = _fake_repo(db_path=Path(":memory:"), engine_url=SimpleNamespace(database=":memory:"))
    assert sam.sql_restart_required(mem_repo, sa.SqlStorageConfig(database="polyweb.db")) is False
    assert sam.sql_restart_required(mem_repo, sa.SqlStorageConfig(database="other.db")) is True

    pg_url = SimpleNamespace(
        host="pg.example.com",
        port=5432,
        database="poly",
        username="admin",
        query={"sslmode": ("require",)},
    )
    pg_repo = _fake_repo(dialect="postgresql", engine_url=pg_url)
    matching = sa.SqlStorageConfig(
        engine="postgresql",
        host="pg.example.com",
        port=5432,
        database="poly",
        username="admin",
        ssl_mode="require",
    )
    assert sam.sql_restart_required(pg_repo, matching) is False
    assert sam.sql_restart_required(pg_repo, matching.model_copy(update={"host": "pg2.io"})) is True
    assert sam.sql_restart_required(pg_repo, matching.model_copy(update={"port": 5433})) is True
    assert sam.sql_restart_required(pg_repo, matching.model_copy(update={"ssl_mode": "prefer"}))
    assert sam.sql_restart_required(pg_repo, sa.SqlStorageConfig(engine="sqlite")) is True
    assert sam.sql_restart_required(_fake_repo(dialect="postgresql"), matching) is False
    pg_no_query = SimpleNamespace(
        host="pg.example.com", port=5432, database="poly", username="admin", query=None
    )
    pg_empty_ssl = SimpleNamespace(
        host="pg.example.com", port=5432, database="poly", username="admin", query={"sslmode": ""}
    )
    prefer_cfg = matching.model_copy(update={"ssl_mode": "prefer"})
    repo_nq = _fake_repo(dialect="postgresql", engine_url=pg_no_query)
    repo_es = _fake_repo(dialect="postgresql", engine_url=pg_empty_ssl)
    assert sam.sql_restart_required(repo_nq, prefer_cfg) is False
    assert sam.sql_restart_required(repo_es, prefer_cfg) is False


def test_merge_validate_vector_otel_headers_and_inline_secrets() -> None:
    live = sm.SystemCacheDefaults(
        backend=cm.CacheBackendKind.QDRANT,
        qdrant_url="https://qdrant.example.com",
        qdrant_collection="col_live",
    )
    vec = sam.merge_vector_update(
        sa.VectorStorageConfig(), sa.VectorStorageUpdate(tls_verify=False), live
    )
    assert vec.engine == "qdrant" and vec.endpoint_url == "https://qdrant.example.com"
    assert vec.collection_name == "col_live" and vec.tls_verify is False

    otel = sam.merge_otel_update(
        sa.OtelStorageConfig(),
        sa.OtelStorageUpdate(mode="dual", endpoint_url="https://otlp.example.com"),
    )
    upd = sa.StorageConfigUpdate(
        expected_revision=0,
        expected_cache_revision=0,
        sql=sa.SqlStorageUpdate(
            dsn=SecretStr("postgresql://user:S3cr3t%40Pw@db.example.com:5432/poly"),
        ),
        vector=sa.VectorStorageUpdate(engine="qdrant", api_key=SecretStr("vec-key")),
        otel=sa.OtelStorageUpdate(
            mode="dual",
            endpoint_url="https://otlp.example.com",
            api_key=SecretStr("otel-key"),
            auth_headers=SecretStr("X-Honeycomb-Team: hc-secret-1\nX-Org: acme"),
        ),
    )
    secrets = sam.extract_inline_secrets(upd)
    assert "S3cr3t@Pw" in secrets and "vec-key" in secrets and "otel-key" in secrets
    assert "hc-secret-1" in secrets and "acme" in secrets

    doc = sa.StorageDocument(vector=vec, otel=otel)
    otel_key, otel_hdr = sam.validate_merged_update(doc, upd, allow_private=False)
    assert otel_key == "otel-key"
    assert otel_hdr == '{"X-Honeycomb-Team":"hc-secret-1","X-Org":"acme"}'
    assert sam.validate_merged_update(
        doc,
        sa.StorageConfigUpdate(
            expected_revision=0, expected_cache_revision=0, vector=sa.VectorStorageUpdate()
        ),
        allow_private=False,
    ) == (None, None)

    sqlite_vec_doc = sa.StorageDocument(vector=sa.VectorStorageConfig(engine="sqlite"))
    with pytest.raises(ss.SettingsValidationError, match="endpoint_url"):
        sam.validate_merged_update(
            sqlite_vec_doc,
            sa.StorageConfigUpdate(
                expected_revision=0,
                expected_cache_revision=0,
                vector=sa.VectorStorageUpdate(engine="sqlite", api_key=SecretStr("orphan")),
            ),
            allow_private=True,
        )

    bad_vec_doc = sa.StorageDocument(vector=sa.VectorStorageConfig(engine="pgvector"))
    with pytest.raises(ss.SettingsValidationError, match="adapter-ready"):
        sam.validate_merged_update(
            bad_vec_doc,
            sa.StorageConfigUpdate(
                expected_revision=0, expected_cache_revision=0, vector=sa.VectorStorageUpdate()
            ),
            allow_private=True,
        )

    no_url_otel = sa.StorageDocument(otel=sa.OtelStorageConfig(mode="local", endpoint_url=None))
    with pytest.raises(ss.SettingsValidationError, match="require an endpoint_url"):
        sam.validate_merged_update(
            no_url_otel,
            sa.StorageConfigUpdate(
                expected_revision=0, otel=sa.OtelStorageUpdate(api_key=SecretStr("k"))
            ),
            allow_private=True,
        )
    with pytest.raises(ValidationError):
        sa.OtelStorageUpdate(auth_headers=SecretStr("Host: evil.com"))
    with pytest.raises(ss.SettingsValidationError, match="required"):
        sam.validate_endpoint(None, allow_private=True, required_msg="endpoint is required")
    with pytest.raises(ss.SettingsValidationError, match="required"):
        sam.validate_endpoint("   ", allow_private=True, required_msg="endpoint is required")
    with pytest.raises(ss.SettingsValidationError, match="private"):
        sam.validate_endpoint("http://127.0.0.1:4318", allow_private=False)

    assert sam.parse_stored_otel_headers(None) == {}
    assert sam.parse_stored_otel_headers('{"X-A": "1"}') == {"X-A": "1"}
    assert sam.parse_stored_otel_headers("{corrupt") == {}
