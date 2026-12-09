"""Database path resolution: process env, argument, local ``.env``, default."""

from pathlib import Path

import pytest

from polyweb.configuration.database import DB_ENV_VAR, DEFAULT_DB_FILENAME, resolve_database_path


@pytest.fixture
def workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(DB_ENV_VAR, raising=False)
    return tmp_path


def _write_env(workdir: Path, text: str) -> None:
    (workdir / ".env").write_text(text, encoding="utf-8")


def test_defaults_when_nothing_configured(workdir: Path) -> None:
    assert resolve_database_path() == Path(DEFAULT_DB_FILENAME)


def test_process_environment_wins_over_argument_and_file(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_env(workdir, f"{DB_ENV_VAR}=from-file.db\n")
    monkeypatch.setenv(DB_ENV_VAR, "from-env.db")

    assert resolve_database_path("from-arg.db") == Path("from-env.db")


def test_empty_process_environment_is_ignored(
    workdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DB_ENV_VAR, "")

    assert resolve_database_path("from-arg.db") == Path("from-arg.db")


def test_argument_wins_over_file(workdir: Path) -> None:
    _write_env(workdir, f"{DB_ENV_VAR}=from-file.db\n")

    assert resolve_database_path(Path("from-arg.db")) == Path("from-arg.db")


def test_reads_the_entry_from_the_local_env_file(workdir: Path) -> None:
    _write_env(
        workdir,
        "# comment line\n"
        "\n"
        "OTHER=ignored.db\n"
        f"# {DB_ENV_VAR}=commented.db\n"
        f"  {DB_ENV_VAR}  =   spaced.db   \n"
        f"{DB_ENV_VAR}=second.db\n",
    )

    assert resolve_database_path() == Path("spaced.db")


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (f'{DB_ENV_VAR}="double.db"', "double.db"),
        (f"{DB_ENV_VAR}='single.db'", "single.db"),
        (f"{DB_ENV_VAR}=a=b.db", "a=b.db"),
    ],
)
def test_unquotes_file_values(workdir: Path, line: str, expected: str) -> None:
    _write_env(workdir, line + "\n")

    assert resolve_database_path() == Path(expected)


@pytest.mark.parametrize(
    "text",
    [
        f"{DB_ENV_VAR}=\n",
        f'{DB_ENV_VAR}=""\n',
        f"{DB_ENV_VAR}\n",
        f"{DB_ENV_VAR}_EXTRA=other.db\n",
        f"X{DB_ENV_VAR}=other.db\n",
    ],
)
def test_empty_or_unrelated_file_entries_fall_back_to_default(workdir: Path, text: str) -> None:
    _write_env(workdir, text)

    assert resolve_database_path() == Path(DEFAULT_DB_FILENAME)


def test_unreadable_env_file_falls_back_to_default(workdir: Path) -> None:
    (workdir / ".env").mkdir()

    assert resolve_database_path() == Path(DEFAULT_DB_FILENAME)
