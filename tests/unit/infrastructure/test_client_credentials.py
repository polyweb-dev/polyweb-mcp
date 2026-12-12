"""Unit tests for client contracts and hardened FileCredentialStore."""

import json
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError

from polyweb.infrastructure import client_credentials as creds
from polyweb.models.client import (
    AuthStatusSummary,
    ClientErrorCode,
    ClientErrorPayload,
    ProfileConfig,
    StoredSession,
    TokenPair,
)

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


def test_client_models_mask_secrets_and_validate() -> None:
    pair = TokenPair(
        access_token=SecretStr("jwt-secret-access"),
        refresh_token=SecretStr("opaque-secret-refresh"),
        expires_in=900,
        refresh_expires_in=3600,
    )
    sess = StoredSession(
        access_token=SecretStr("jwt-secret-access"),
        refresh_token=SecretStr("opaque-secret-refresh"),
        api_key=SecretStr("fs_live_supersecret"),
        user_email="admin@example.com",
    )
    for sec in ("jwt-secret-access", "opaque-secret-refresh", "fs_live_supersecret"):
        assert sec not in repr(pair) and sec not in pair.model_dump_json()
        assert sec not in repr(sess) and sec not in sess.model_dump_json()
    with pytest.raises(ValidationError):
        TokenPair.model_validate(
            {"access_token": "", "refresh_token": "x", "expires_in": 1, "refresh_expires_in": 2}
        )
    with pytest.raises(ValidationError):
        ProfileConfig(name="../escape", api_url="https://api.example.com")
    with pytest.raises(ValidationError):
        ClientErrorPayload.model_validate({"code": "not_found", "detail": "x", "extra": 1})
    s = AuthStatusSummary(
        profile="default",
        api_url="https://a.test",
        authenticated=False,
        auth_source="none",
        has_refresh_token=False,
        has_api_key=False,
    )
    assert s.auth_source == "none" and len(ClientErrorCode) == 14


def test_validate_api_base_url_and_key_prefix() -> None:
    for url, allow_http, expected in [
        ("https://api.example.com/", False, "https://api.example.com"),
        ("  https://api.example.com/v1/  ", False, "https://api.example.com/v1"),
        ("http://localhost:8201/", False, "http://localhost:8201"),
        ("http://127.0.0.1:8201", False, "http://127.0.0.1:8201"),
        ("http://127.0.0.9:8201/", False, "http://127.0.0.9:8201"),
        ("http://[::1]:8201/", False, "http://[::1]:8201"),
        ("http://internal.corp:8201/", True, "http://internal.corp:8201"),
    ]:
        assert creds.validate_api_base_url(url, allow_insecure_http=allow_http) == expected
    for bad in (
        "http://api.example.com",
        "http://127.evil.com",
        "ftp://api.example.com",
        "",
        "   ",
        "https://",
        "https://user:pass@api.example.com",
        "https://@api.example.com",
        "https://api.example.com?foo=1",
        "https://api.example.com#frag",
        "https://api.example.com/a b",
        "https://api.example.com\n",
        "https://api.example.com:99999",
    ):
        with pytest.raises(ValueError):
            creds.validate_api_base_url(bad)
    assert creds.is_project_api_key("fs_live_abc123") is True
    assert creds.is_project_api_key("eyJhbGciOiJIUzI1NiJ9") is False


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({creds.ENV_CONFIG_DIR: "/tmp/pw", "XDG_CONFIG_HOME": "/tmp/xdg"}, Path("/tmp/pw")),
        ({"XDG_CONFIG_HOME": "/tmp/xdg"}, Path("/tmp/xdg/polyweb")),
        ({}, Path.home() / ".config" / "polyweb"),
    ],
)
def test_default_config_dir_precedence(env: dict[str, str], expected: Path) -> None:
    assert creds.default_config_dir(env) == expected


def test_profile_crud_active_switching_and_modes(tmp_path: Path) -> None:
    store = creds.FileCredentialStore(tmp_path / "cfg")
    assert store.active_profile_name() == creds.DEFAULT_PROFILE_NAME
    assert store.list_profiles() == [] and store.get_profile() is None

    prod = store.upsert_profile(
        ProfileConfig(name="prod", api_url="https://api.example.com/"), activate=True
    )
    local = store.upsert_profile(ProfileConfig(name="local", api_url="http://127.0.0.1:8201/"))
    assert prod.api_url == "https://api.example.com" and local.api_url == "http://127.0.0.1:8201"
    assert [p.name for p in store.list_profiles()] == ["local", "prod"]
    assert store.active_profile_name() == "prod" and store.get_profile() == prod

    store.set_active_profile("local")
    assert store.active_profile_name() == "local"
    with pytest.raises(creds.CredentialStoreError):
        store.set_active_profile("missing")
    with pytest.raises(ValueError):
        store.upsert_profile(ProfileConfig(name="bad", api_url="http://remote.example.com"))

    if os.name == "posix":
        assert stat.S_IMODE(store.config_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(store.profiles_path.stat().st_mode) == 0o600

    store.save_session("local", StoredSession(api_key=SecretStr("fs_live_localkey")))
    assert store.delete_profile("local") is True and store.delete_profile("local") is False
    assert store.active_profile_name() == "prod" and store.load_session("local") is None


def test_session_persistence_clear_corruption_and_permissions(tmp_path: Path) -> None:
    store = creds.FileCredentialStore(tmp_path / "cfg")
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    session = StoredSession(
        access_token=SecretStr("tok-access"),
        refresh_token=SecretStr("tok-refresh"),
        access_expires_at=now + timedelta(minutes=15),
        refresh_expires_at=now + timedelta(days=7),
        api_key=SecretStr("fs_live_keptkey"),
        user_email="ops@example.com",
        updated_at=now,
    )
    store.save_session("default", session)
    loaded = store.load_session()
    assert loaded and loaded.access_token and loaded.access_token.get_secret_value() == "tok-access"
    assert loaded.refresh_token and loaded.refresh_token.get_secret_value() == "tok-refresh"
    assert loaded.api_key and loaded.api_key.get_secret_value() == "fs_live_keptkey"
    assert not list(store.config_dir.glob("*.tmp"))

    store.clear_session("default", clear_api_key=False)
    after = store.load_session("default")
    assert after and after.access_token is None and after.refresh_token is None
    assert after.api_key and after.api_key.get_secret_value() == "fs_live_keptkey"

    store.clear_session("default", clear_api_key=True)
    assert store.load_session("default") is None
    store.clear_session("missing")

    if os.name == "posix":
        store.save_session("default", session)
        os.chmod(store.credentials_path, 0o644)
        with pytest.raises(creds.CredentialStoreError, match="chmod 600"):
            store.load_session("default")
        os.chmod(store.credentials_path, 0o600)

    store.credentials_path.write_text(
        '{"profiles": {"default": {"access_token": 123}}}', encoding="utf-8"
    )
    with pytest.raises(creds.CredentialStoreError) as exc_info:
        store.load_session("default")
    assert "123" not in str(exc_info.value)


@pytest.mark.parametrize(
    "target", ["config_dir", "profiles.json", "credentials.json", ".credentials.lock"]
)
def test_symlink_and_non_dir_attacks_refused(tmp_path: Path, target: str) -> None:
    decoy = tmp_path / "decoy"
    decoy.write_text("{}", encoding="utf-8")
    cfg_dir = tmp_path / "cfg"
    if target == "config_dir":
        cfg_dir.symlink_to(tmp_path)
        with pytest.raises(creds.CredentialStoreError, match="symlink"):
            creds.FileCredentialStore(cfg_dir).list_profiles()
        return

    cfg_dir.mkdir(mode=0o700)
    (cfg_dir / target).symlink_to(decoy)
    store = creds.FileCredentialStore(cfg_dir)
    with pytest.raises(creds.CredentialStoreError, match="symlink"):
        if target == "profiles.json":
            store.list_profiles()
        elif target == "credentials.json":
            store.load_session("default")
        else:
            with store.refresh_lock("default"):
                pass

    not_dir = tmp_path / "not_a_dir"
    not_dir.write_text("x", encoding="utf-8")
    with pytest.raises(creds.CredentialStoreError, match="not a directory"):
        creds.FileCredentialStore(not_dir).list_profiles()


def test_refresh_lock_holds_exclusive_flock_and_releases(tmp_path: Path) -> None:
    store = creds.FileCredentialStore(tmp_path / "cfg")
    with pytest.raises(creds.CredentialStoreError), store.refresh_lock("INVALID NAME"):
        pass
    if os.name == "posix" and fcntl is not None:
        with store.refresh_lock("default"):
            assert stat.S_IMODE(store.lock_path.stat().st_mode) == 0o600
            fd2 = os.open(store.lock_path, os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd2, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd2)
        fd3 = os.open(store.lock_path, os.O_RDWR)
        try:
            fcntl.flock(fd3, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd3, fcntl.LOCK_UN)
        finally:
            os.close(fd3)


def test_resolve_target_precedence_and_dotenv_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text(
        f"{creds.ENV_ADMIN_TOKEN}=ignored\n{creds.ENV_API_KEY}=fs_live_no\n", encoding="utf-8"
    )
    saved_pid, env_pid, arg_pid = uuid4(), uuid4(), uuid4()
    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.upsert_profile(
        ProfileConfig(name="dev", api_url="https://dev.example.com", default_project_id=saved_pid),
        activate=True,
    )

    t0 = store.resolve_target(environ={})
    assert t0.profile_name == "dev" and t0.api_url == "https://dev.example.com"
    assert t0.project_id == saved_pid and t0.env_admin_token is None and t0.env_api_key is None

    env = {
        creds.ENV_PROFILE: "dev",
        creds.ENV_API_URL: "http://internal.corp:8201/",
        creds.ENV_ALLOW_INSECURE_HTTP: "yes",
        creds.ENV_PROJECT_ID: str(env_pid),
        creds.ENV_ADMIN_TOKEN: "env-jwt-secret",
        creds.ENV_API_KEY: "fs_live_env_secret",
    }
    t1 = store.resolve_target(environ=env)
    assert t1.api_url == "http://internal.corp:8201" and t1.allow_insecure_http is True
    assert t1.project_id == env_pid and t1.env_admin_token is not None
    assert t1.env_admin_token.get_secret_value() == "env-jwt-secret"
    assert "env-jwt-secret" not in repr(t1) and "fs_live_env_secret" not in repr(t1)

    t2 = store.resolve_target(api_url="https://override.test/", project_id=arg_pid, environ=env)
    assert t2.api_url == "https://override.test" and t2.project_id == arg_pid
    with pytest.raises(ValueError):
        store.resolve_target(allow_insecure_http=False, environ=env)
    with pytest.raises(creds.CredentialStoreError):
        store.resolve_target(environ={creds.ENV_ALLOW_INSECURE_HTTP: "maybe"})
    with pytest.raises(creds.CredentialStoreError):
        store.resolve_target(environ={creds.ENV_PROJECT_ID: "not-a-uuid"})
    assert json.loads(store.profiles_path.read_text(encoding="utf-8"))["active_profile"] == "dev"
