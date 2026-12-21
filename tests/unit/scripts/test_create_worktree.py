"""Regression tests for worktree .env generation in scripts/linux/create_worktree.sh."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from polyweb.configuration.config import Settings
from polyweb.infrastructure.browser_auth import (
    BROWSER_CLIENT_HEADER,
    BROWSER_CLIENT_VALUE,
    validate_browser_request,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
CREATE_WORKTREE_SH = REPO_ROOT / "scripts" / "linux" / "create_worktree.sh"

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None,
    reason="bash and git are required to exercise scripts/linux/create_worktree.sh",
)


def _init_repo_with_env(tmp_path: Path, env_bytes: bytes) -> tuple[Path, dict[str, str]]:
    """Create a minimal git repository with ``.env`` and an isolated process env."""

    repo = tmp_path / "repo"
    repo.mkdir()
    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    codegraph_stub = stub_bin / "codegraph"
    codegraph_stub.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
    codegraph_stub.chmod(codegraph_stub.stat().st_mode | stat.S_IXUSR)

    proc_env = os.environ.copy()
    proc_env["PATH"] = f"{stub_bin}{os.pathsep}{proc_env.get('PATH', '')}"
    proc_env["HOME"] = str(tmp_path)
    proc_env["GIT_CONFIG_NOSYSTEM"] = "1"

    git_cfg = [
        "git",
        "-c",
        "init.defaultBranch=main",
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
    ]
    subprocess.run([*git_cfg, "init", str(repo)], check=True, env=proc_env, capture_output=True)
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    subprocess.run([*git_cfg, "-C", str(repo), "add", "README.md"], check=True, env=proc_env)
    subprocess.run(
        [*git_cfg, "-C", str(repo), "commit", "-m", "initial"],
        check=True,
        env=proc_env,
        capture_output=True,
    )
    (repo / ".env").write_bytes(env_bytes)
    return repo, proc_env


def _run_create_worktree(
    repo: Path,
    proc_env: dict[str, str],
    *args: str,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(CREATE_WORKTREE_SH), *args],
        cwd=repo,
        env=proc_env,
        capture_output=True,
        text=True,
        check=False,
    )


def _browser_scope(origin: str) -> dict[str, object]:
    return {
        "headers": [
            (b"origin", origin.encode("ascii")),
            (BROWSER_CLIENT_HEADER.encode("ascii"), BROWSER_CLIENT_VALUE.encode("ascii")),
        ]
    }


@pytest.mark.parametrize(
    ("env_bytes", "expected_origins", "expect_crlf", "expect_bom"),
    [
        pytest.param(
            (
                b"VITE_PORT=5174\r\n"
                b'POLYWEB_AUTH_BROWSER_ORIGINS=\'["http://127.0.0.1:5174", '
                b'"http://localhost:5174", "http://localhost:3000"]\'\r\n'
            ),
            [
                "http://127.0.0.1:5174",
                "http://localhost:5174",
                "http://localhost:3000",
                "http://localhost:5176",
                "http://127.0.0.1:5176",
            ],
            True,
            False,
            id="single-quoted-json-crlf",
        ),
        pytest.param(
            b'POLYWEB_AUTH_BROWSER_ORIGINS=["http://localhost:5174"]\n',
            [
                "http://localhost:5174",
                "http://localhost:5176",
                "http://127.0.0.1:5176",
            ],
            False,
            False,
            id="unquoted-json",
        ),
        pytest.param(
            b'POLYWEB_AUTH_BROWSER_ORIGINS="[\\"http://localhost:5174\\"]"\n',
            [
                "http://localhost:5174",
                "http://localhost:5176",
                "http://127.0.0.1:5176",
            ],
            False,
            False,
            id="double-quoted-escaped-json",
        ),
        pytest.param(
            b"POLYWEB_AUTH_BROWSER_ORIGINS=http://localhost:5174,http://127.0.0.1:5174\n",
            [
                "http://localhost:5174",
                "http://127.0.0.1:5174",
                "http://localhost:5176",
                "http://127.0.0.1:5176",
            ],
            False,
            False,
            id="unquoted-csv",
        ),
        pytest.param(
            b'POLYWEB_AUTH_BROWSER_ORIGINS="http://localhost:5174, http://127.0.0.1:5174"\n',
            [
                "http://localhost:5174",
                "http://127.0.0.1:5174",
                "http://localhost:5176",
                "http://127.0.0.1:5176",
            ],
            False,
            False,
            id="quoted-csv",
        ),
        pytest.param(
            b'POLYWEB_AUTH_BROWSER_ORIGINS=["http://LOCALHOST:5176/", "http://localhost:5174"]\n',
            [
                "http://localhost:5176",
                "http://localhost:5174",
                "http://127.0.0.1:5176",
            ],
            False,
            False,
            id="deduplicates-existing-origin",
        ),
        pytest.param(
            b"POLYWEB_AUTH_BROWSER_ORIGINS=\n",
            ["http://localhost:5176", "http://127.0.0.1:5176"],
            False,
            False,
            id="empty-value",
        ),
        pytest.param(
            b'POLYWEB_AUTH_BROWSER_ORIGINS=""\n',
            ["http://localhost:5176", "http://127.0.0.1:5176"],
            False,
            False,
            id="empty-double-quoted",
        ),
        pytest.param(
            b'# POLYWEB_AUTH_BROWSER_ORIGINS=["https://search.example.com"]\nVITE_PORT=5174',
            ["http://localhost:5176", "http://127.0.0.1:5176"],
            False,
            False,
            id="commented-out-no-trailing-newline",
        ),
        pytest.param(
            b'\xef\xbb\xbfPOLYWEB_AUTH_BROWSER_ORIGINS=["http://localhost:5174"]\n',
            [
                "http://localhost:5174",
                "http://localhost:5176",
                "http://127.0.0.1:5176",
            ],
            False,
            True,
            id="utf8-bom-line-one",
        ),
    ],
)
def test_create_worktree_updates_auth_browser_origins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_bytes: bytes,
    expected_origins: list[str],
    expect_crlf: bool,
    expect_bom: bool,
) -> None:
    """Slot 2 (polyweb_wt_2 -> VITE_PORT=5176) adds both loopback origins cleanly."""

    monkeypatch.delenv("POLYWEB_AUTH_BROWSER_ORIGINS", raising=False)
    repo, proc_env = _init_repo_with_env(tmp_path, env_bytes)

    result = _run_create_worktree(repo, proc_env, "feat/wt2-origins", "polyweb_wt_2", "docker")
    assert result.returncode == 0, result.stdout + result.stderr

    wt_env = tmp_path / "polyweb_wt_2" / ".env"
    raw = wt_env.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") is expect_bom
    if expect_crlf:
        assert b"\r\n" in raw

    settings = Settings(_env_file=wt_env)
    assert settings.auth_browser_origins == expected_origins

    allowed = frozenset(settings.auth_browser_origins)
    assert validate_browser_request(_browser_scope("http://localhost:5176"), allowed)
    assert validate_browser_request(_browser_scope("http://127.0.0.1:5176"), allowed)


def test_create_worktree_explicit_slot_and_unslotted_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit --slot 3 adds :5177 origins; unslotted worktree leaves .env unchanged."""

    monkeypatch.delenv("POLYWEB_AUTH_BROWSER_ORIGINS", raising=False)
    seed_env = b'POLYWEB_AUTH_BROWSER_ORIGINS=["http://localhost:5174"]\nVITE_PORT=5174\n'
    repo, proc_env = _init_repo_with_env(tmp_path, seed_env)

    slotted = _run_create_worktree(
        repo, proc_env, "feat/slot3", "custom-slot3", "docker", "--slot", "3"
    )
    assert slotted.returncode == 0, slotted.stdout + slotted.stderr
    slot3_settings = Settings(_env_file=tmp_path / "custom-slot3" / ".env")
    assert slot3_settings.auth_browser_origins == [
        "http://localhost:5174",
        "http://localhost:5177",
        "http://127.0.0.1:5177",
    ]

    unslotted = _run_create_worktree(repo, proc_env, "feat/no-slot", "custom-plain", "docker")
    assert unslotted.returncode == 0, unslotted.stdout + unslotted.stderr
    assert (tmp_path / "custom-plain" / ".env").read_bytes() == seed_env


def test_create_worktree_rejects_malformed_json_origins(tmp_path: Path) -> None:
    """Malformed JSON in POLYWEB_AUTH_BROWSER_ORIGINS fails instead of silently corrupting."""

    repo, proc_env = _init_repo_with_env(
        tmp_path,
        b'POLYWEB_AUTH_BROWSER_ORIGINS=["http://localhost:5174\n',
    )

    result = _run_create_worktree(repo, proc_env, "feat/bad-json", "polyweb_wt_2", "docker")
    assert result.returncode != 0
    assert "POLYWEB_AUTH_BROWSER_ORIGINS" in (result.stdout + result.stderr)
