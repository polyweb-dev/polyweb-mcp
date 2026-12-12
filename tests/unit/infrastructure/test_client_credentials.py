"""Unit tests for client contracts and hardened FileCredentialStore."""

import json
import os
import stat
import threading
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import SecretStr, ValidationError

from polyweb.infrastructure import client_credentials as creds
from polyweb.models import client as mc

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None


def test_client_models_mask_secrets_and_validate() -> None:
    s1, s2, s3 = SecretStr("jwt-sec"), SecretStr("ref-sec"), SecretStr("fs_live_sec")
    pair = mc.TokenPair(access_token=s1, refresh_token=s2, expires_in=900, refresh_expires_in=3600)
    sess = mc.StoredSession(access_token=s1, refresh_token=s2, api_key=s3, user_email="a@e.com")
    for sec in ("jwt-sec", "ref-sec", "fs_live_sec"):
        assert sec not in repr(pair) and sec not in pair.model_dump_json()
        assert sec not in repr(sess) and sec not in sess.model_dump_json()
    for k in ("access_token", "refresh_token", "api_key"):
        with pytest.raises(ValidationError):
            mc.StoredSession.model_validate({k: ""})
    with pytest.raises(ValidationError):
        mc.ProfileConfig(name="../escape", api_url="https://api.example.com")
    with pytest.raises(ValidationError):
        mc.ClientErrorPayload.model_validate({"code": "not_found", "detail": "x", "extra": 1})
    s = mc.AuthStatusSummary(
        profile="default",
        api_url="https://a.test",
        authenticated=False,
        auth_source="none",
        has_refresh_token=False,
        has_api_key=False,
    )
    assert s.auth_source == "none" and len(mc.ClientErrorCode) == 14


def test_validate_api_base_url_and_key_prefix() -> None:
    good = (
        ("https://a.test/", False, "https://a.test"),
        ("  https://a.test/v1/  ", False, "https://a.test/v1"),
        ("http://localhost:8201/", False, "http://localhost:8201"),
        ("http://127.0.0.1:8201", False, "http://127.0.0.1:8201"),
        ("http://127.0.0.9:8201/", False, "http://127.0.0.9:8201"),
        ("http://[::1]:8201/", False, "http://[::1]:8201"),
        ("http://internal.corp:8201/", True, "http://internal.corp:8201"),
    )
    assert all(creds.validate_api_base_url(u, allow_insecure_http=a) == e for u, a, e in good)
    bad_groups = (
        ("http://a.test", "http://127.evil.com", "ftp://a.test", "", "   ", "https://"),
        ("https://u:p@a.test", "https://@a.test", "https://a.test?q=1", "https://a.test#f"),
        ("https://a.test/a b", "https://a.test\n", "https://a.test:99999", "https://a.test:0"),
        ("https://a.test:", "https://a.test/a\\b", "https://a.test/a;b", "http://[::1%25lo]:8201"),
        ("https://a.test/a/../b", "https://a.test\u2028", "https://a.test\x85"),
    )
    for u in (u for grp in bad_groups for u in grp):
        with pytest.raises(ValueError):
            creds.validate_api_base_url(u)
    assert creds.is_project_api_key("  fs_live_abc123 ") and not creds.is_project_api_key("eyJ")
    for env, exp in (
        ({creds.ENV_CONFIG_DIR: "/tmp/pw", "XDG_CONFIG_HOME": "/tmp/xdg"}, Path("/tmp/pw")),
        ({"XDG_CONFIG_HOME": "/tmp/xdg"}, Path("/tmp/xdg/polyweb")),
        ({}, Path.home() / ".config" / "polyweb"),
    ):
        assert creds.default_config_dir(env) == exp


def test_profile_crud_schema_validation_and_modes(tmp_path: Path) -> None:
    store = creds.FileCredentialStore(tmp_path / "cfg")
    assert store.active_profile_name() == creds.DEFAULT_PROFILE_NAME
    assert store.list_profiles() == [] and store.get_profile() is None
    prod = store.upsert_profile(
        mc.ProfileConfig(name="prod", api_url="https://api.example.com/"), activate=True
    )
    local = store.upsert_profile(mc.ProfileConfig(name="local", api_url="http://127.0.0.1:8201/"))
    assert prod.api_url == "https://api.example.com" and local.api_url == "http://127.0.0.1:8201"
    assert [p.name for p in store.list_profiles()] == ["local", "prod"]
    store.set_active_profile("local")
    assert store.active_profile_name() == "local"
    for bad_name in ("missing", "prod\n"):
        with pytest.raises(creds.CredentialStoreError):
            store.set_active_profile(bad_name)
    if os.name == "posix":
        assert stat.S_IMODE(store.config_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(store.profiles_path.stat().st_mode) == 0o600
        for p, bad_m, ok_m, msg in (
            (store.profiles_path, 0o664, 0o600, "chmod 600"),
            (store.config_dir, 0o775, 0o700, "chmod 700"),
        ):
            os.chmod(p, bad_m)
            with pytest.raises(creds.CredentialStoreError, match=msg):
                store.list_profiles()
            os.chmod(p, ok_m)
    store.save_session("local", mc.StoredSession(api_key=SecretStr("fs_live_localkey")))
    assert store.delete_profile("local") is True and store.delete_profile("local") is False
    assert store.active_profile_name() == "prod" and store.load_session("local") is None
    for bad_doc in (
        {"version": True, "active_profile": "prod", "profiles": {}},
        {"version": 2, "active_profile": "prod", "profiles": {}},
        {"version": 1, "profiles": {"other": {"name": "prod", "api_url": "https://a.test"}}},
        {"version": 1, "profiles": {"prod": {"name": "prod", "api_url": "http://remote.test"}}},
    ):
        store.profiles_path.write_text(json.dumps(bad_doc), encoding="utf-8")
        with pytest.raises(creds.CredentialStoreError):
            store.list_profiles()


def test_session_persistence_clear_secret_free_errors_and_fifo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = creds.FileCredentialStore(tmp_path / "cfg")
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    s = SecretStr
    session = mc.StoredSession(
        access_token=s("tok-access"),
        refresh_token=s("tok-refresh"),
        access_expires_at=now + timedelta(minutes=15),
        api_key=s("fs_live_keptkey"),
        user_email="ops@example.com",
        updated_at=now,
    )
    store.upsert_profile(mc.ProfileConfig(name="default", api_url="https://a.test"))
    store.save_session("default", session)
    loaded = store.load_session()
    assert loaded and loaded.access_token == SecretStr("tok-access")
    assert loaded.api_key == SecretStr("fs_live_keptkey") and not list(
        store.config_dir.glob("*.tmp")
    )
    store.clear_session("default", clear_api_key=False)
    after = store.load_session("default")
    assert after and after.access_token is None and after.api_key == SecretStr("fs_live_keptkey")
    store.clear_session("default", clear_api_key=True)
    assert store.load_session("default") is None
    if os.name == "posix":
        store.save_session("default", session)
        os.chmod(store.credentials_path, 0o644)
        with pytest.raises(creds.CredentialStoreError, match="chmod 600"):
            store.load_session("default")
        os.chmod(store.credentials_path, 0o600)
        uid = os.geteuid()
        for label, fn in (
            ("profiles", store.list_profiles),
            ("credentials", lambda: store.load_session("default")),
            ("credential lock", lambda: store.acquire_lock("default")),
        ):
            seq = iter((uid, uid + 1))
            monkeypatch.setattr(os, "geteuid", lambda s=seq: next(s))
            with pytest.raises(creds.CredentialStoreError, match=f"{label} is not owned"):
                fn()
        monkeypatch.undo()
    for bad_txt in (
        '{"profiles": {"default": {"access_token": "fs_live_plaintext_secret"',
        '{"profiles": {"default": {"access_token": ""}}}',
    ):
        store.credentials_path.write_text(bad_txt, encoding="utf-8")
        with pytest.raises(creds.CredentialStoreError) as exc_info:
            store.load_session("default")
        assert exc_info.value.__cause__ is None
        assert "fs_live_plaintext_secret" not in "".join(traceback.format_exception(exc_info.value))
    if os.name == "posix" and hasattr(os, "mkfifo"):
        store.credentials_path.unlink()
        os.mkfifo(store.credentials_path, 0o600)
        with pytest.raises(creds.CredentialStoreError, match="regular file"):
            store.load_session("default")


@pytest.mark.parametrize(
    "target", ["config_dir", "profiles.json", "credentials.json", ".credentials.lock"]
)
def test_symlink_read_write_and_non_dir_refused(tmp_path: Path, target: str) -> None:
    decoy, cfg_dir = tmp_path / "decoy", tmp_path / "cfg"
    decoy.write_text("{}", encoding="utf-8")
    if target == "config_dir":
        cfg_dir.symlink_to(tmp_path)
        with pytest.raises(creds.CredentialStoreError, match="symlink"):
            creds.FileCredentialStore(cfg_dir).list_profiles()
        not_dir = tmp_path / "not_a_dir"
        not_dir.write_text("x", encoding="utf-8")
        bad_store, sess = (
            creds.FileCredentialStore(not_dir),
            mc.StoredSession(api_key=SecretStr("fs_live_x")),
        )
        for fn in (
            bad_store.list_profiles,
            lambda: bad_store.save_session("default", sess),
            lambda: bad_store.refresh_lock("default").__enter__(),
        ):
            with pytest.raises(creds.CredentialStoreError, match="not a directory"):
                fn()
        with pytest.raises(creds.CredentialStoreError, match="cannot create"):
            creds.FileCredentialStore(not_dir / "nested").save_session("default", sess)
        return
    cfg_dir.mkdir(mode=0o700)
    (cfg_dir / target).symlink_to(decoy)
    store = creds.FileCredentialStore(cfg_dir)
    with pytest.raises(creds.CredentialStoreError, match="symlink"):
        if target == "profiles.json":
            store.upsert_profile(mc.ProfileConfig(name="p", api_url="https://a.test"))
        elif target == "credentials.json":
            store.save_session("default", mc.StoredSession(api_key=SecretStr("fs_live_x")))
        else:
            with store.refresh_lock("default"):
                pass


def test_refresh_lock_reentrant_and_concurrent_rmw_safe(tmp_path: Path) -> None:
    store = creds.FileCredentialStore(tmp_path / "cfg")
    with pytest.raises(creds.CredentialStoreError), store.refresh_lock("INVALID NAME"):
        pass
    with store.refresh_lock("default"):
        store.save_session("default", mc.StoredSession(api_key=SecretStr("fs_live_nested")))
        if os.name == "posix" and fcntl is not None:
            assert stat.S_IMODE(store.lock_path.stat().st_mode) == 0o600
            fd2 = os.open(store.lock_path, os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd2, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd2)
    errs: list[Exception] = []

    def writer(idx: int) -> None:
        try:
            for j in range(5):
                s = mc.StoredSession(api_key=SecretStr(f"fs_live_{idx}_{j}"))
                store.save_session(f"p{idx}", s)
        except Exception as exc:
            errs.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errs and all(
        store.load_session(f"p{i}") == mc.StoredSession(api_key=SecretStr(f"fs_live_{i}_4"))
        for i in range(4)
    )


def test_resolve_target_precedence_insecure_isolation_and_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    for var in (creds.ENV_ADMIN_TOKEN, creds.ENV_API_KEY, creds.ENV_API_URL, creds.ENV_PROFILE):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv(creds.ENV_ALLOW_INSECURE_HTTP, raising=False)
    (tmp_path / ".env").write_text(f"{creds.ENV_ADMIN_TOKEN}=no\n{creds.ENV_API_KEY}=fs_live_no\n")
    saved_pid, env_pid, arg_pid = uuid4(), uuid4(), uuid4()
    store = creds.FileCredentialStore(tmp_path / "cfg")
    store.upsert_profile(
        mc.ProfileConfig(
            name="dev",
            api_url="http://dev.local:8201",
            default_project_id=saved_pid,
            allow_insecure_http=True,
        ),
        activate=True,
    )
    t0 = store.resolve_target()
    assert t0.profile_name == "dev" and t0.api_url == "http://dev.local:8201"
    assert t0.allow_insecure_http is True and t0.project_id == saved_pid
    assert t0.env_admin_token is None and t0.env_api_key is None
    with pytest.raises(ValueError):
        store.resolve_target(api_url="http://other.remote.test", environ={})
    env = {
        creds.ENV_PROFILE: "dev",
        creds.ENV_API_URL: "http://internal.corp:8201/",
        creds.ENV_ALLOW_INSECURE_HTTP: "yes",
        creds.ENV_PROJECT_ID: str(env_pid),
        creds.ENV_ADMIN_TOKEN: "env-jwt-secret",
        creds.ENV_API_KEY: "fs_live_env_secret",
    }
    t1 = store.resolve_target(environ=env)
    assert t1.api_url == "http://internal.corp:8201" and t1.project_id == env_pid
    assert "env-jwt-secret" not in repr(t1) and "fs_live_env_secret" not in repr(t1)
    t2 = store.resolve_target(api_url="https://override.test/", project_id=arg_pid, environ=env)
    assert t2.api_url == "https://override.test" and t2.project_id == arg_pid
    with pytest.raises(ValueError):
        store.resolve_target(allow_insecure_http=False, environ=env)
    for bad_env in ({creds.ENV_ALLOW_INSECURE_HTTP: "maybe"}, {creds.ENV_PROJECT_ID: "bad-uuid"}):
        with pytest.raises(creds.CredentialStoreError):
            store.resolve_target(environ=bad_env)
