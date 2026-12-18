"""Unit tests for enterprise storage admin Pydantic contracts, DSN parser, and header parser."""

from __future__ import annotations

import pytest
from pydantic import SecretStr, ValidationError

from polyweb.models import storage_admin as sa


@pytest.mark.parametrize(
    ("raw", "engine", "host", "port", "db", "user", "pw", "ssl_mode", "dep"),
    [
        (
            "sqlite:///polyweb.db",
            "sqlite",
            None,
            None,
            "polyweb.db",
            None,
            None,
            "disable",
            "local",
        ),
        (
            "sqlite+aiosqlite:////var/lib/pw.db",
            "sqlite",
            None,
            None,
            "/var/lib/pw.db",
            None,
            None,
            "disable",
            "local",
        ),
        (
            "postgres://admin:s%40cret@db.neon.tech/prod?sslmode=require",
            "postgresql",
            "db.neon.tech",
            5432,
            "prod",
            "admin",
            "s@cret",
            "require",
            "cloud",
        ),
        (
            "postgresql+psycopg://u:secretpw9@localhost:5433/app",
            "postgresql",
            "localhost",
            5433,
            "app",
            "u",
            "secretpw9",
            "prefer",
            "local",
        ),
        (
            "mysql+pymysql://root:pw@10.0.0.5/poly?ssl_mode=verify-full",
            "mysql",
            "10.0.0.5",
            3306,
            "poly",
            "root",
            "pw",
            "verify-full",
            "cloud",
        ),
        (
            "mariadb://u:secretpw9@[::1]:3307/mdb",
            "mysql",
            "::1",
            3307,
            "mdb",
            "u",
            "secretpw9",
            "prefer",
            "local",
        ),
    ],
)
def test_parse_sql_dsn_variants_and_redaction(
    raw: str,
    engine: str,
    host: str | None,
    port: int | None,
    db: str,
    user: str | None,
    pw: str | None,
    ssl_mode: str,
    dep: str,
) -> None:
    cfg, secret, redacted, explicit_ssl = sa.parse_sql_dsn(raw)
    assert (cfg.engine, cfg.host, cfg.port, cfg.database, cfg.username) == (
        engine,
        host,
        port,
        db,
        user,
    )
    assert (cfg.ssl_mode, cfg.deployment_mode) == (ssl_mode, dep)
    assert explicit_ssl is ("ssl" in raw)
    assert (secret.get_secret_value() if secret else None) == pw
    if pw:
        assert pw not in redacted
        assert "***@" in redacted


@pytest.mark.parametrize(
    "bad_dsn",
    [
        "",
        "not-a-url",
        "postgresql://user:pw@host/db with spaces",
        "oracle://u:p@host/db",
        "sqlite:///",
        "postgresql://u:p@host:0/db",
        "postgresql://u:p@host:99999/db",
        "postgresql://u:p@host/",
        "postgresql://u:p@host/db?sslmode=bogus",
    ],
)
def test_parse_sql_dsn_rejects_invalid_inputs(bad_dsn: str) -> None:
    with pytest.raises(ValueError):
        sa.parse_sql_dsn(bad_dsn)


def test_parse_auth_headers_and_model_validators() -> None:
    assert sa.parse_auth_headers('{"X-API-Key": "tok1", "X-Org": "acme"}') == {
        "X-API-Key": "tok1",
        "X-Org": "acme",
    }
    assert sa.parse_auth_headers("Authorization: Bearer abc\nX-Tenant: t1\n") == {
        "Authorization": "Bearer abc",
        "X-Tenant": "t1",
    }
    assert sa.parse_auth_headers("   ") == {}
    for bad in (
        "{bad-json",
        '["list"]',
        '{"X-Num": 123}',
        '{"Bad Key": "v"}',
        "no-colon",
        "X-A: val\x00",
        "Host: evil.com",
        "Content-Length: 99",
        "Transfer-Encoding: chunked",
        "Connection: close",
        "Content-Type: text/plain",
    ):
        with pytest.raises(ValueError):
            sa.parse_auth_headers(bad)

    for bad_col in ("bad..col", "valid_name\n"):
        with pytest.raises(ValidationError):
            sa.VectorStorageConfig(collection_name=bad_col)

    with pytest.raises(ValidationError):
        sa.SqlStorageConfig(host="bad\nhost")
    with pytest.raises(ValidationError):
        sa.SqlStorageUpdate(password=SecretStr("pw"), clear_password=True)
    with pytest.raises(ValidationError):
        sa.VectorStorageUpdate(api_key=SecretStr("k"), clear_api_key=True)
    with pytest.raises(ValidationError):
        sa.OtelStorageUpdate(api_key=SecretStr("k"), clear_api_key=True)
    with pytest.raises(ValidationError):
        sa.OtelStorageUpdate(auth_headers=SecretStr("X-A: b"), clear_auth_headers=True)
    with pytest.raises(ValidationError):
        sa.StorageConfigUpdate(expected_revision=0)

    assert sa.VectorStorageConfig(collection_name="valid_col").collection_name == "valid_col"
    assert sa.SqlStorageConfig(host="  db.example.com  ").host == "db.example.com"
    upd = sa.StorageConfigUpdate(
        expected_revision=1,
        sql=sa.SqlStorageUpdate(password=SecretStr("pw")),
        vector=sa.VectorStorageUpdate(api_key=SecretStr("vk")),
        otel=sa.OtelStorageUpdate(api_key=SecretStr("ok"), auth_headers=SecretStr("X-A: b")),
    )
    assert upd.sql is not None and upd.vector is not None and upd.otel is not None

    view = sa.VectorStorageView()
    assert all(isinstance(entry, sa.VectorEngineCatalogEntry) for entry in view.available_engines)
    assert (
        sa.format_redacted_dsn(sa.SqlStorageConfig(), has_password=False) == "sqlite:///polyweb.db"
    )
    pg_no_pw = sa.SqlStorageConfig(
        engine="postgresql", host="db.example.com", database="prod", username="app"
    )
    assert (
        sa.format_redacted_dsn(pg_no_pw, has_password=False)
        == "postgresql://app@db.example.com:5432/prod?sslmode=prefer"
    )
