"""Build identity, version metadata, and release-policy helpers."""

from __future__ import annotations

import json
import os
import re
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import cast

from polyweb.models.release import BuildInfo, ReleaseChannel

DEFAULT_DOCS_ORIGIN = "https://docs.polyweb.dev"
DB_AUTO_UPGRADE_ENV_VAR = "POLYWEB_DB_AUTO_UPGRADE"
BUILD_INFO_ENV_VAR = "POLYWEB_BUILD_INFO_PATH"
_FALLBACK_VERSION = "0.1.0"
_VALID_CHANNELS: frozenset[str] = frozenset({"stable", "beta", "nightly", "dev"})
_SEMVER_MINOR_RE = re.compile(r"^v?(\d+)\.(\d+)\.")


def current_package_version() -> str:
    """Return the installed ``polyweb`` distribution version."""

    try:
        return package_version("polyweb")
    except PackageNotFoundError:
        return _FALLBACK_VERSION


def db_auto_upgrade_enabled() -> bool:
    """Return whether runtime startup may automatically upgrade known prior DB revisions.

    Defaults to ``True`` for single-command local/Docker setups. Managed updater
    stacks set ``POLYWEB_DB_AUTO_UPGRADE=false`` so containers refuse to boot
    until the host updater creates an external backup and runs ``polyweb-db upgrade``.
    """

    raw = os.environ.get(DB_AUTO_UPGRADE_ENV_VAR)
    if raw is None:
        return True
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def release_slug(version: str) -> str:
    """Convert a version string like ``0.1.0-beta.1`` into a docs release slug."""

    normalized = version.removeprefix("v")
    return "v" + re.sub(r"[^0-9A-Za-z]+", "-", normalized).strip("-").lower()


def docs_urls_for_build(
    version: str,
    channel: ReleaseChannel,
    *,
    docs_origin: str = DEFAULT_DOCS_ORIGIN,
) -> tuple[str, str]:
    """Return ``(guide_url, release_notes_url)`` for one build identity."""

    origin = docs_origin.rstrip("/")
    notes_url = f"{origin}/releases/{release_slug(version)}/"
    if channel == "nightly":
        return f"{origin}/nightly/", notes_url
    if channel == "beta":
        return f"{origin}/beta/", notes_url
    if channel == "stable":
        match = _SEMVER_MINOR_RE.match(version)
        if match is not None:
            minor_line = f"v{match.group(1)}.{match.group(2)}"
            return f"{origin}/versions/{minor_line}/", notes_url
    return f"{origin}/", notes_url


def _candidate_build_info_paths(explicit: Path | None) -> list[Path]:
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    env_path = os.environ.get(BUILD_INFO_ENV_VAR)
    if env_path:
        candidates.append(Path(env_path))
    candidates.append(Path(__file__).resolve().parents[1] / "build-info.json")
    candidates.append(Path("/app/build-info.json"))
    return candidates


def _parse_build_info_file(candidate: Path) -> dict[str, str]:
    if not candidate.is_file():
        return {}
    try:
        parsed = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): str(v) for k, v in parsed.items() if v is not None}


def _read_baked_build_info(explicit: Path | None) -> dict[str, str]:
    for candidate in _candidate_build_info_paths(explicit):
        parsed = _parse_build_info_file(candidate)
        if parsed:
            return parsed
    return {}


def load_build_info(
    *,
    alembic_head: str = "",
    build_info_path: Path | None = None,
    docs_origin: str = DEFAULT_DOCS_ORIGIN,
) -> BuildInfo:
    """Resolve the running build identity from package metadata and baked build JSON."""

    baked = _read_baked_build_info(build_info_path)
    version = baked.get("version") or current_package_version()
    raw_channel = baked.get("channel") or os.environ.get("POLYWEB_RELEASE_CHANNEL", "dev")
    channel: ReleaseChannel = (
        cast(ReleaseChannel, raw_channel) if raw_channel in _VALID_CHANNELS else "dev"
    )
    git_sha = baked.get("git_sha") or "dev"
    built_at = baked.get("built_at") or "unknown"
    resolved_head = alembic_head or baked.get("alembic_head") or ""
    guide_url, notes_url = docs_urls_for_build(version, channel, docs_origin=docs_origin)
    return BuildInfo(
        version=version,
        git_sha=git_sha,
        channel=channel,
        built_at=built_at,
        alembic_head=resolved_head,
        docs_url=guide_url,
        release_notes_url=notes_url,
    )


__all__ = [
    "BUILD_INFO_ENV_VAR",
    "DB_AUTO_UPGRADE_ENV_VAR",
    "DEFAULT_DOCS_ORIGIN",
    "current_package_version",
    "db_auto_upgrade_enabled",
    "docs_urls_for_build",
    "load_build_info",
    "release_slug",
]
