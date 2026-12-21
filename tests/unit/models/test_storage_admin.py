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
            "postgresql://u:secretpw9@[::1]:5433/pgdb?ssl_mode=verify-full",
            "postgresql",
            "::1",
            5433,
            "pgdb",
            "u",
            "secretpw9",
            "verify-full",
            "local",
        ),
        (
            "postgresql://user:@db.example.com/app",
            "postgresql",
            "db.example.com",
            5432,
            "app",
            "user",
            None,
            "prefer",
            "cloud",
        ),
        (
            "postgresql://:secretpw9@db.example.com/app",
            "postgresql",
            "db.example.com",
            5432,
            "app",
            None,
            "secretpw9",
            "prefer",
            "cloud",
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
    else:
        assert "***@" not in redacted


@pytest.mark.parametrize(
    "bad_dsn",
    [
        "",
        "not-a-url",
        "postgresql://user:pw@host/db with spaces",
        "mysql://root:pw@10.0.0.5/poly",
        "mysql+pymysql://root:pw@10.0.0.5/poly",
        "mariadb://u:pw@localhost:3306/mdb",
        "oracle://u:p@host/db",
        "sqlite:///",
        "sqlite://somehost/foo.db",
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
    assert sa.parse_auth_headers("Authorization: Bearer abc\r\nX-Tenant: t1\r\n") == {
        "Authorization": "Bearer abc",
        "X-Tenant": "t1",
    }
    assert sa.parse_auth_headers("   ") == {}
    for bad in (
        "{bad-json",
        '["list"]',
        '{"X-Num": 123}',
        '{"Bad Key": "v"}',
        '{"Authorization": "a", "authorization": "b"}',
        "Authorization: Bearer a\nauthorization: Bearer b",
        "no-colon",
        "X-A: val\x00",
        "X-A: 1\x0bX-B: 2",
        "X-A: 1\x0cX-B: 2",
        "X-A: 1\u2028X-B: 2",
        "X-A: 1\rX-B: 2",
        " \x0b ",
        "X-A: caf\u00e9",
        "Host: evil.com",
        "Content-Length: 99",
        "Transfer-Encoding: chunked",
        "Connection: close",
        "Content-Type: text/plain",
        "Te: trailers",
        "Upgrade: h2c",
        "Keep-Alive: timeout=5",
        "Trailer: X-Foo",
        "Content-Encoding: gzip",
        "Proxy-Connection: keep-alive",
    ):
        with pytest.raises(ValueError):
            sa.parse_auth_headers(bad)

    for bad_col in ("bad..col", "valid_name\n"):
        with pytest.raises(ValidationError):
            sa.VectorStorageConfig(collection_name=bad_col)

    for bad_host in ("bad\nhost", "bad host", "a/b", "u@host", "host?q=1", "host#frag", "a\\b"):
        with pytest.raises(ValidationError):
            sa.SqlStorageConfig(host=bad_host)
    for bad_sql_upd in (
        {"password": SecretStr("pw"), "clear_password": True},
        {"dsn": SecretStr("postgresql://u:pw@host/db"), "clear_password": True},
        {"dsn": SecretStr("postgresql://u:pw@host/db"), "password": SecretStr("pw2")},
        {"dsn": SecretStr("not-a-dsn")},
        {"dsn": SecretStr("postgresql://u:p@h/" + "a" * (sa.MAX_SECRET_CHARS + 1))},
        {"password": SecretStr("p" * (sa.MAX_SECRET_CHARS + 1))},
        {"password": SecretStr("bad\npw")},
    ):
        with pytest.raises(ValidationError):
            sa.SqlStorageUpdate.model_validate(bad_sql_upd)
    for bad_key in (
        "k" * (sa.MAX_SECRET_CHARS + 1),
        "bad key",
        "bad\nkey",
        "bad-caf\u00e9",
    ):
        with pytest.raises(ValidationError):
            sa.VectorStorageUpdate(api_key=SecretStr(bad_key))
        with pytest.raises(ValidationError):
            sa.OtelStorageUpdate(api_key=SecretStr(bad_key))
    with pytest.raises(ValidationError):
        sa.VectorStorageUpdate(api_key=SecretStr("k"), clear_api_key=True)
    with pytest.raises(ValidationError):
        sa.OtelStorageUpdate(api_key=SecretStr("k"), clear_api_key=True)
    with pytest.raises(ValidationError):
        sa.OtelStorageUpdate(auth_headers=SecretStr("X-A: b"), clear_auth_headers=True)
    with pytest.raises(ValidationError):
        sa.OtelStorageUpdate(auth_headers=SecretStr("no-colon"))
    with pytest.raises(ValidationError):
        sa.OtelStorageUpdate(auth_headers=SecretStr("X-A: " + "v" * sa.MAX_AUTH_HEADERS_CHARS))
    with pytest.raises(ValidationError):
        sa.VectorStorageConfig.model_validate({"timeout_seconds": True})
    with pytest.raises(ValidationError):
        sa.OtelStorageConfig.model_validate({"sampling_ratio": True})
    with pytest.raises(ValidationError):
        sa.SqlStorageConfig.model_validate({"engine": "mysql"})
    with pytest.raises(ValidationError):
        sa.StorageConfigUpdate(expected_revision=0)
    with pytest.raises(ValidationError, match="expected_cache_revision"):
        sa.StorageConfigUpdate(
            expected_revision=0,
            vector=sa.VectorStorageUpdate(engine="qdrant", endpoint_url="https://q.example.com"),
        )

    assert sa.VectorStorageConfig(collection_name="valid_col").collection_name == "valid_col"
    assert sa.SqlStorageConfig(host="  db.example.com  ").host == "db.example.com"
    assert sa.VectorStorageUpdate(api_key=SecretStr("   ")).api_key is None
    assert sa.OtelStorageUpdate(auth_headers=SecretStr("   ")).auth_headers is None
    upd = sa.StorageConfigUpdate(
        expected_revision=1,
        expected_cache_revision=2,
        sql=sa.SqlStorageUpdate(password=SecretStr("pw")),
        vector=sa.VectorStorageUpdate(api_key=SecretStr("vk")),
        otel=sa.OtelStorageUpdate(api_key=SecretStr("ok"), auth_headers=SecretStr("X-A: b")),
    )
    assert upd.sql is not None and upd.vector is not None and upd.otel is not None
    assert upd.expected_cache_revision == 2
    resp = sa.StorageConfigResponse(
        revision=1,
        cache_revision=3,
        allow_private_endpoints=True,
        sql=sa.SqlStorageView(),
        vector=sa.VectorStorageView(),
        otel=sa.OtelStorageView(),
    )
    assert (resp.cache_revision, resp.allow_private_endpoints) == (3, True)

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
    pg_enc = sa.SqlStorageConfig(
        engine="postgresql", host="db.example.com", database="my/db?x", username="user@corp"
    )
    assert (
        sa.format_redacted_dsn(pg_enc, has_password=True)
        == "postgresql://user%40corp:***@db.example.com:5432/my%2Fdb%3Fx?sslmode=prefer"
    )
    pg_pw_only = sa.SqlStorageConfig(
        engine="postgresql", host="db.example.com", database="prod", username=None
    )
    assert (
        sa.format_redacted_dsn(pg_pw_only, has_password=True)
        == "postgresql://:***@db.example.com:5432/prod?sslmode=prefer"
    )
