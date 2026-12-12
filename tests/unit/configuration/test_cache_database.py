"""Unit tests for cache runtime settings and safe cache DB path resolution."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from pydantic import ValidationError

from polyweb.configuration.config import Settings
from polyweb.configuration.database import (
    CACHE_DB_ENV_VAR,
    DEFAULT_CACHE_DB_FILENAME,
    is_real_database_path,
    resolve_cache_database_path,
)

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(CACHE_DB_ENV_VAR, raising=False)
    monkeypatch.delenv("POLYWEB_CACHE_ENABLED", raising=False)
    return tmp_path


def _write_env(workdir: Path, text: str) -> None:
    (workdir / ".env").write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------- Settings


def test_settings_cache_defaults_and_env_overrides(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    defaults = Settings(_env_file=None)
    assert defaults.cache_enabled is True
    assert defaults.cache_db is None

    monkeypatch.setenv("POLYWEB_CACHE_ENABLED", "false")
    monkeypatch.setenv("POLYWEB_CACHE_DB", " /var/lib/polyweb/custom-cache.db ")
    overridden = Settings(_env_file=None)
    assert overridden.cache_enabled is False
    assert overridden.cache_db == "/var/lib/polyweb/custom-cache.db"


def test_settings_cache_db_normalizes_blank_and_path_values() -> None:
    assert Settings(_env_file=None, cache_db="").cache_db is None
    assert Settings(_env_file=None, cache_db="   ").cache_db is None
    assert Settings(_env_file=None, cache_db=Path("/tmp/my-cache.db")).cache_db == (
        "/tmp/my-cache.db"
    )
    assert Settings(_env_file=None, cache_db="~/sub/cache.db").cache_db == "~/sub/cache.db"
    assert Settings(_env_file=None, cache_db=":memory:").cache_db == ":memory:"
    assert (
        Settings(_env_file=None, cache_db="file::memory:?cache=shared").cache_db
        == "file::memory:?cache=shared"
    )
    assert (
        Settings(_env_file=None, cache_db="file:mem?mode=memory").cache_db == "file:mem?mode=memory"
    )


@pytest.mark.parametrize(
    "bad_value",
    [
        pytest.param("bad\x00cache.db", id="nul-byte"),
        pytest.param("file::memory:\x00", id="uri-memory-nul"),
        pytest.param(123, id="int"),
        pytest.param(MagicMock(), id="magicmock"),
        pytest.param(MagicMock(spec=Path), id="magicmock-spec-path"),
        pytest.param(MagicMock(spec=str), id="magicmock-spec-str"),
        pytest.param(Path(""), id="path-empty"),
        pytest.param("/tmp/dir/", id="trailing-slash"),
        pytest.param("/tmp/dir/ ", id="trailing-slash-space"),
        pytest.param("C:\\data\\", id="trailing-backslash"),
        pytest.param(".", id="dot"),
        pytest.param("..", id="dotdot"),
        pytest.param("/tmp/dir/.", id="trailing-dot"),
        pytest.param("/tmp/dir/..", id="trailing-dotdot"),
        pytest.param("file:/tmp/foo.db", id="file-uri"),
        pytest.param("file:/tmp/foo.db?mode=rwc", id="file-uri-rwc"),
        pytest.param("file:///tmp/foo.db", id="file-uri-triple-slash"),
        pytest.param("/tmp/foo.db-wal", id="wal-sidecar"),
        pytest.param("/tmp/foo.db-shm", id="shm-sidecar"),
        pytest.param("/tmp/FOO.DB-WAL", id="wal-sidecar-upper"),
        pytest.param("~", id="bare-tilde"),
        pytest.param("~/", id="tilde-slash"),
    ],
)
def test_settings_cache_db_rejects_invalid_values(bad_value: object) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, cache_db=bad_value)  # type: ignore[arg-type]


def test_env_example_documents_cache_controls() -> None:
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "POLYWEB_CACHE_ENABLED=true" in env_example
    assert "# POLYWEB_CACHE_DB=" in env_example


# --------------------------------------------------------------------------- is_real_database_path


@pytest.mark.parametrize(
    "candidate",
    [
        "polyweb.db",
        Path("polyweb.db"),
        "/var/lib/polyweb/app.db",
        Path("/var/lib/polyweb/worktree data/polyweb data.db"),
        "no-extension-db",
        "  /tmp/spaced.db  ",
    ],
)
def test_is_real_database_path_accepts_real_filesystem_paths(candidate: object) -> None:
    assert is_real_database_path(candidate) is True


@pytest.mark.parametrize(
    "candidate",
    [
        pytest.param(None, id="none"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="whitespace"),
        pytest.param(Path(""), id="path-empty"),
        pytest.param(Path("."), id="path-dot"),
        pytest.param(Path(".."), id="path-dotdot"),
        pytest.param(Path("/"), id="path-root"),
        pytest.param("/tmp/dir/", id="trailing-slash"),
        pytest.param("/tmp/dir/ ", id="trailing-slash-space"),
        pytest.param("C:\\data\\", id="trailing-backslash"),
        pytest.param("C:\\data\\ ", id="trailing-backslash-space"),
        pytest.param("/tmp/foo/.", id="trailing-dot"),
        pytest.param("/tmp/foo/..", id="trailing-dotdot"),
        pytest.param("C:\\foo\\.", id="trailing-backslash-dot"),
        pytest.param("C:\\foo\\..", id="trailing-backslash-dotdot"),
        pytest.param("/tmp/foo.db-wal", id="wal-sidecar"),
        pytest.param("/tmp/foo.db-shm", id="shm-sidecar"),
        pytest.param("/tmp/FOO.DB-WAL", id="wal-sidecar-upper"),
        pytest.param("/tmp/FOO.DB-SHM", id="shm-sidecar-upper"),
        pytest.param("~", id="bare-tilde"),
        pytest.param(" ~ ", id="spaced-tilde"),
        pytest.param("~/", id="tilde-slash"),
        pytest.param("bad\x00path.db", id="str-nul"),
        pytest.param(Path("bad\x00path.db"), id="path-nul"),
        pytest.param(":memory:", id="str-memory"),
        pytest.param(Path(":memory:"), id="path-memory"),
        pytest.param(" :MEMORY: ", id="spaced-upper-memory"),
        pytest.param("file::memory:", id="uri-memory"),
        pytest.param("file::memory:?cache=shared", id="uri-memory-shared"),
        pytest.param("file:memdb1?mode=memory&cache=shared", id="uri-mode-memory"),
        pytest.param("file:/tmp/foo.db?mode=rwc", id="uri-rwc"),
        pytest.param("file:///tmp/foo.db", id="uri-triple-slash"),
        pytest.param("file:foo.db?cache=shared", id="uri-relative"),
        pytest.param("file:", id="uri-bare"),
        pytest.param("FILE:/tmp/foo.db", id="uri-upper"),
        pytest.param(123, id="int"),
        pytest.param(["polyweb.db"], id="list"),
        pytest.param(MagicMock(), id="magicmock"),
        pytest.param(Mock(), id="mock"),
        pytest.param(MagicMock().database_path, id="magicmock-attr"),
        pytest.param(MagicMock(spec=Path), id="magicmock-spec-path"),
        pytest.param(MagicMock(spec=str), id="magicmock-spec-str"),
    ],
)
def test_is_real_database_path_rejects_mocks_memory_and_invalid_values(
    candidate: object,
) -> None:
    assert is_real_database_path(candidate) is False


# ------------------------------------------------------------------ resolve_cache_database_path


def test_defaults_when_nothing_configured(workdir: Path) -> None:
    assert resolve_cache_database_path() == Path(DEFAULT_CACHE_DB_FILENAME)


@pytest.mark.parametrize(
    ("primary", "expected"),
    [
        (Path("polyweb.db"), Path("polyweb-cache.db")),
        ("/var/data/app.db", Path("/var/data/app-cache.db")),
        (Path("/var/data/polyweb.dev.db"), Path("/var/data/polyweb.dev-cache.db")),
        (
            Path("/var/data/worktree data/polyweb data.db"),
            Path("/var/data/worktree data/polyweb data-cache.db"),
        ),
        (Path("/var/data/mydb"), Path("/var/data/mydb-cache.db")),
    ],
)
def test_derives_sibling_companion_path_beside_primary_db(
    workdir: Path, primary: str | Path, expected: Path
) -> None:
    assert resolve_cache_database_path(primary) == expected


def test_explicit_override_wins_over_env_file_and_primary(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env(workdir, f"{CACHE_DB_ENV_VAR}=from-file-cache.db\n")
    monkeypatch.setenv(CACHE_DB_ENV_VAR, "from-env-cache.db")

    resolved = resolve_cache_database_path(
        "/var/data/app.db",
        explicit_cache_database="/custom/explicit-cache.db",
    )
    assert resolved == Path("/custom/explicit-cache.db")


def test_process_env_wins_over_dotenv_and_primary(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env(workdir, f"{CACHE_DB_ENV_VAR}=from-file-cache.db\n")
    monkeypatch.setenv(CACHE_DB_ENV_VAR, "from-env-cache.db")

    assert resolve_cache_database_path("/var/data/app.db") == Path("from-env-cache.db")


def test_empty_process_env_falls_back_to_dotenv_then_sibling(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CACHE_DB_ENV_VAR, "   ")
    _write_env(workdir, f'{CACHE_DB_ENV_VAR}="from-file-cache.db"\n')

    assert resolve_cache_database_path("/var/data/app.db") == Path("from-file-cache.db")

    (workdir / ".env").unlink()
    assert resolve_cache_database_path("/var/data/app.db") == Path("/var/data/app-cache.db")


@pytest.mark.parametrize(
    "memory_spec",
    [
        ":memory:",
        Path(":memory:"),
        " :memory: ",
        "file::memory:?cache=shared",
        "file:unit?mode=memory&cache=shared",
    ],
)
def test_memory_primary_returns_none_even_if_env_sets_cache_db(
    workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
    memory_spec: str | Path,
) -> None:
    monkeypatch.setenv(CACHE_DB_ENV_VAR, "env-cache.db")
    _write_env(workdir, f"{CACHE_DB_ENV_VAR}=file-cache.db\n")

    assert resolve_cache_database_path(memory_spec) is None
    assert resolve_cache_database_path(memory_spec, explicit_cache_database="explicit.db") is None
    assert sorted(p.name for p in workdir.iterdir()) == [".env"]


def test_memory_override_disables_file_cache(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env(workdir, f"{CACHE_DB_ENV_VAR}=file-cache.db\n")
    assert (
        resolve_cache_database_path("/var/data/app.db", explicit_cache_database=":memory:") is None
    )

    monkeypatch.setenv(CACHE_DB_ENV_VAR, ":memory:")
    assert resolve_cache_database_path("/var/data/app.db") is None


@pytest.mark.parametrize(
    "invalid_candidate",
    [
        pytest.param(MagicMock(), id="magicmock"),
        pytest.param(MagicMock().database_path, id="magicmock-attr"),
        pytest.param(MagicMock(spec=Path), id="magicmock-spec-path"),
        pytest.param(MagicMock(spec=str), id="magicmock-spec-str"),
        pytest.param(Mock(), id="mock"),
        pytest.param(123, id="int"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="whitespace"),
        pytest.param("bad\x00path.db", id="nul-byte"),
        pytest.param(Path("."), id="path-dot"),
    ],
)
def test_rb_bug_1_rejects_mock_and_invalid_candidates_without_filesystem_leaks(
    workdir: Path,
    monkeypatch: pytest.MonkeyPatch,
    invalid_candidate: object,
) -> None:
    monkeypatch.setenv(CACHE_DB_ENV_VAR, str(workdir / "should-not-be-used.db"))

    assert resolve_cache_database_path(invalid_candidate) is None
    assert (
        resolve_cache_database_path(
            workdir / "real.db",
            explicit_cache_database=invalid_candidate,
        )
        is None
    )
    assert list(workdir.iterdir()) == []


def test_resolve_cache_database_path_strips_expands_tilde_and_rejects_cwd_traps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(CACHE_DB_ENV_VAR, raising=False)

    assert resolve_cache_database_path(Path(f"  {tmp_path}/app.db  ")) == (
        tmp_path / "app-cache.db"
    )
    assert (
        resolve_cache_database_path(
            tmp_path / "app.db",
            explicit_cache_database=Path(f"  {tmp_path}/custom-cache.db  "),
        )
        == tmp_path / "custom-cache.db"
    )
    assert resolve_cache_database_path("~/sub/app.db") == home / "sub" / "app-cache.db"
    assert resolve_cache_database_path(Path("~/sub/app.db")) == home / "sub" / "app-cache.db"
    assert (
        resolve_cache_database_path(
            tmp_path / "app.db",
            explicit_cache_database="~/sub/cache.db",
        )
        == home / "sub" / "cache.db"
    )

    traps: tuple[object, ...] = (
        "file:/tmp/foo.db?mode=rwc",
        Path("file:/tmp/foo.db?mode=rwc"),
        f"{tmp_path}/ ",
        Path(f"{tmp_path}/ "),
        f"{tmp_path}/.",
        f"{tmp_path}/..",
        f"{tmp_path}/foo.db-wal",
        f"{tmp_path}/foo.db-shm",
        "~",
        Path("~"),
    )
    for trap in traps:
        assert resolve_cache_database_path(trap) is None, f"primary trap accepted: {trap!r}"
        assert (
            resolve_cache_database_path(tmp_path / "app.db", explicit_cache_database=trap) is None
        ), f"explicit trap accepted: {trap!r}"

    assert list(cwd.iterdir()) == []
