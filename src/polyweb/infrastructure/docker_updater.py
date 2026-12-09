"""Docker Compose runtime adapter for the host-side Polyweb updater."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import httpx

from polyweb.models.release import BackupCheckpoint, InstalledState, ReleaseChannel, UpgradeStep
from polyweb.persistence.database_backup import (
    backup_database_with_key,
    restore_database_with_key,
    snapshot_database_for_rehearsal,
)
from polyweb.persistence.database_migrations import database_status

_DEFAULT_DOCKER_TIMEOUT_SECONDS = 300.0
_MIGRATION_CONTAINER_PREFIX = "polyweb-migrate-"


@dataclass(frozen=True)
class DockerUpdaterConfig:
    """Fixed host configuration limiting the updater to one Compose project."""

    compose_project: str
    compose_file: Path
    database_path: Path
    encryption_key_file: Path | None
    api_base_url: str = "http://127.0.0.1:8001"
    mcp_base_url: str = "http://127.0.0.1:8000"
    ui_base_url: str = "http://127.0.0.1:3000"
    readiness_timeout_seconds: float = 90.0
    docker_timeout_seconds: float = _DEFAULT_DOCKER_TIMEOUT_SECONDS
    env_override_file: Path | None = None


def _run_docker(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = _DEFAULT_DOCKER_TIMEOUT_SECONDS,
) -> str:
    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        args,
        check=False,
        capture_output=True,
        text=True,
        env=merged_env,
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"command failed ({' '.join(args)}): {detail}")
    return proc.stdout.strip()


def _probe_json_once(url: str) -> tuple[dict[str, object] | None, str]:
    try:
        resp = httpx.get(url, timeout=5.0)
    except Exception as error:
        return None, str(error)
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code} from {url}"
    parsed = resp.json()
    if isinstance(parsed, dict):
        return {str(k): v for k, v in parsed.items()}, ""
    return None, f"non-object JSON from {url}"


def _wait_for_json(url: str, timeout: float) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    last_error = "timeout"
    while time.monotonic() < deadline:
        payload, last_error = _probe_json_once(url)
        if payload is not None:
            return payload
        time.sleep(1.0)
    raise RuntimeError(f"readiness probe failed for {url}: {last_error}")


class DockerComposeRuntimeBackend:
    """Executes digest-pinned Compose upgrades for one fixed Polyweb project."""

    def __init__(self, config: DockerUpdaterConfig) -> None:
        if config.env_override_file is not None and config.env_override_file.name == ".env":
            raise ValueError(
                "env_override_file must be a dedicated file (for example .env.release), not .env"
            )
        self._cfg = config

    def _compose_cmd(self, *extra: str) -> list[str]:
        cmd = [
            "docker",
            "compose",
            "-p",
            self._cfg.compose_project,
            "-f",
            str(self._cfg.compose_file),
        ]
        if self._cfg.env_override_file is not None and self._cfg.env_override_file.is_file():
            base_env = self._cfg.compose_file.parent / ".env"
            if base_env.is_file():
                cmd.extend(["--env-file", str(base_env)])
            cmd.extend(["--env-file", str(self._cfg.env_override_file)])
        cmd.extend(extra)
        return cmd

    def _container_repo_digests(self, service: str) -> list[str]:
        cid = _run_docker(
            self._compose_cmd("ps", "-q", service), timeout=self._cfg.docker_timeout_seconds
        )
        if not cid:
            return []
        img_id = _run_docker(
            ["docker", "inspect", "--format", "{{.Image}}", cid.splitlines()[0]],
            timeout=self._cfg.docker_timeout_seconds,
        )
        digests_raw = _run_docker(
            ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", img_id],
            timeout=self._cfg.docker_timeout_seconds,
        )
        digests = json.loads(digests_raw) if digests_raw else []
        if isinstance(digests, list):
            return [str(item) for item in digests]
        return []

    def _assert_service_digest(self, service: str, expected_image: str) -> None:
        if not expected_image:
            return
        digests = self._container_repo_digests(service)
        if expected_image not in digests:
            raise RuntimeError(
                f"service {service!r} running digests {digests} do not include {expected_image}"
            )

    @staticmethod
    def _coerce_channel(raw: object) -> ReleaseChannel:
        text = str(raw or "beta")
        return (
            cast(ReleaseChannel, text) if text in {"stable", "beta", "nightly", "dev"} else "beta"
        )

    def inspect_installed(self) -> InstalledState:
        db_state = database_status(self._cfg.database_path)
        ready = _wait_for_json(f"{self._cfg.api_base_url}/health/ready", timeout=10.0)
        api_digests = self._container_repo_digests("api")
        ui_digests = self._container_repo_digests("ui")
        return InstalledState(
            version=str(ready.get("version") or "0.1.0"),
            channel=self._coerce_channel(ready.get("channel")),
            backend_digest=api_digests[0] if api_digests else "",
            ui_digest=ui_digests[0] if ui_digests else "",
            alembic_revision=db_state.current_revision or "",
            git_sha=str(ready.get("git_sha") or ""),
        )

    def check_disk_space(self, required_bytes: int) -> None:
        usage = shutil.disk_usage(self._cfg.database_path.parent)
        db_size = self._cfg.database_path.stat().st_size if self._cfg.database_path.is_file() else 0
        needed = max(required_bytes, db_size * 3)
        if usage.free < needed:
            raise RuntimeError(f"insufficient disk space: {usage.free} bytes free, need {needed}")

    def pull_image(self, image_ref: str) -> None:
        _run_docker(["docker", "pull", image_ref], timeout=self._cfg.docker_timeout_seconds)

    def rehearse_chain(self, steps: list[UpgradeStep]) -> None:
        """Rehearse every ordered step sequentially on ONE isolated snapshot of the live DB."""

        with tempfile.TemporaryDirectory(prefix="polyweb-rehearse-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            rehearsal_db = snapshot_database_for_rehearsal(self._cfg.database_path, tmp_path)
            for step in steps:
                if not step.requires_migration:
                    continue
                _run_docker(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "-v",
                        f"{tmp_path}:/rehearsal",
                        "-e",
                        "POLYWEB_DB=/rehearsal/polyweb.db",
                        step.backend_image,
                        "uv",
                        "run",
                        "--no-sync",
                        "polyweb-db",
                        "upgrade",
                    ],
                    timeout=self._cfg.docker_timeout_seconds,
                )
                after = database_status(rehearsal_db)
                if after.current_revision != step.expected_alembic_revision:
                    raise RuntimeError(
                        f"rehearsal for {step.to_version} produced schema "
                        f"{after.current_revision}, expected {step.expected_alembic_revision}"
                    )

    def _stop_stray_migration_containers(self) -> None:
        prefix = f"{_MIGRATION_CONTAINER_PREFIX}{self._cfg.compose_project}-"
        ids = _run_docker(
            ["docker", "ps", "-q", "--filter", f"name=^{prefix}"],
            timeout=self._cfg.docker_timeout_seconds,
        )
        for cid in ids.splitlines():
            if cid.strip():
                _run_docker(["docker", "rm", "-f", cid.strip()], timeout=60.0)

    def quiesce_writers(self) -> None:
        self._stop_stray_migration_containers()
        _run_docker(
            self._compose_cmd("stop", "mcp", "api"), timeout=self._cfg.docker_timeout_seconds
        )

    def create_backup(self, step_dir: Path) -> BackupCheckpoint:
        return backup_database_with_key(
            self._cfg.database_path,
            step_dir,
            encryption_key_file=self._cfg.encryption_key_file,
        )

    def run_migration(self, job_id: str, step_index: int, step: UpgradeStep) -> str:
        name = f"{_MIGRATION_CONTAINER_PREFIX}{self._cfg.compose_project}-{job_id}-{step_index}"
        _run_docker(
            self._compose_cmd(
                "run",
                "--rm",
                "--no-deps",
                "--name",
                name,
                "api",
                "uv",
                "run",
                "--no-sync",
                "polyweb-db",
                "upgrade",
            ),
            env={"POLYWEB_BACKEND_IMAGE": step.backend_image, "POLYWEB_UI_IMAGE": step.ui_image},
            timeout=self._cfg.docker_timeout_seconds,
        )
        state = database_status(self._cfg.database_path)
        if not state.current_revision:
            raise RuntimeError("database has no Alembic revision after migration")
        return state.current_revision

    def start_stack(self, backend_image: str, ui_image: str) -> None:
        if self._cfg.env_override_file is not None:
            override = self._cfg.env_override_file
            override.parent.mkdir(parents=True, exist_ok=True)
            content = (
                f"POLYWEB_BACKEND_IMAGE={backend_image}\n"
                f"POLYWEB_UI_IMAGE={ui_image}\n"
                "POLYWEB_DB_AUTO_UPGRADE=false\n"
            )
            tmp = override.with_name(f".{override.name}.tmp")
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, override)
        _run_docker(
            self._compose_cmd("up", "-d", "--no-build"),
            env={
                "POLYWEB_BACKEND_IMAGE": backend_image,
                "POLYWEB_UI_IMAGE": ui_image,
                "POLYWEB_DB_AUTO_UPGRADE": "false",
            },
            timeout=self._cfg.docker_timeout_seconds,
        )

    def verify_stack(self, step: UpgradeStep) -> None:
        api_ready = _wait_for_json(
            f"{self._cfg.api_base_url}/health/ready", self._cfg.readiness_timeout_seconds
        )
        if api_ready.get("version") != step.to_version:
            raise RuntimeError(
                f"API reported version {api_ready.get('version')}, expected {step.to_version}"
            )
        if api_ready.get("alembic_revision") != step.expected_alembic_revision:
            raise RuntimeError(
                f"API reported schema {api_ready.get('alembic_revision')}, "
                f"expected {step.expected_alembic_revision}"
            )
        mcp_ready = _wait_for_json(
            f"{self._cfg.mcp_base_url}/health", self._cfg.readiness_timeout_seconds
        )
        if mcp_ready.get("version") != step.to_version:
            raise RuntimeError(
                f"MCP reported version {mcp_ready.get('version')}, expected {step.to_version}"
            )
        ui_info = _wait_for_json(
            f"{self._cfg.ui_base_url}/build-info.json", self._cfg.readiness_timeout_seconds
        )
        if ui_info.get("version") != step.to_version:
            raise RuntimeError(
                f"UI reported version {ui_info.get('version')}, expected {step.to_version}"
            )
        self._assert_service_digest("api", step.backend_image)
        self._assert_service_digest("mcp", step.backend_image)
        self._assert_service_digest("ui", step.ui_image)

    def verify_rollback_stack(self, backend_image: str, ui_image: str, schema: str) -> None:
        api_ready = _wait_for_json(
            f"{self._cfg.api_base_url}/health/ready", self._cfg.readiness_timeout_seconds
        )
        if api_ready.get("alembic_revision") != schema:
            raise RuntimeError(
                f"rolled-back API schema {api_ready.get('alembic_revision')} != expected {schema}"
            )
        _wait_for_json(f"{self._cfg.mcp_base_url}/health", self._cfg.readiness_timeout_seconds)
        _wait_for_json(
            f"{self._cfg.ui_base_url}/build-info.json", self._cfg.readiness_timeout_seconds
        )
        self._assert_service_digest("api", backend_image)
        self._assert_service_digest("mcp", backend_image)
        self._assert_service_digest("ui", ui_image)

    def restore_backup(
        self,
        backup_dir: Path,
        *,
        expected_db_sha256: str,
        expected_key_sha256: str | None,
        expected_revision: str,
    ) -> BackupCheckpoint:
        return restore_database_with_key(
            backup_dir,
            self._cfg.database_path,
            encryption_key_file=self._cfg.encryption_key_file,
            expected_db_sha256=expected_db_sha256,
            expected_key_sha256=expected_key_sha256,
            expected_revision=expected_revision,
        )


__all__ = ["DockerComposeRuntimeBackend", "DockerUpdaterConfig"]
