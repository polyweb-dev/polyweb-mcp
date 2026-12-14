#!/usr/bin/env python3
"""Publish bounded CI report bundles through the standard Gitea package API."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import socket
import sqlite3
import ssl
import struct
import sys
import tempfile
import time
import zipfile
from collections.abc import Generator
from pathlib import Path

HOST = "gitea.thiocyanate.dev"
TAILNET_IP = "100.64.0.2"
OWNER = "polyweb"
MAX_BYTES = 256 * 1024 * 1024
MAX_FILES = 2000
WORKFLOWS = {
    "api-unit": "unit-tests.log",
    "api-integration": "integration-tests.log",
    "api-bdd": "bdd-acceptance-tests.log",
    "api-live": "live-provider-tests.log",
    "api-mutation": "mutation-tests.log",
    "api-latency": "routing-latency-tests.log",
    "provider-mock": "provider-mock-tests.log",
    "ui-quality": "ui-quality.log",
    "ui-mutation": "ui-mutation.log",
    "ui-bdd": "ui-bdd-tests.log",
    "code-quality-crap": "code-quality-crap.log",
    "ui-bombadil": "ui-bombadil.log",
    "formal-tla": "formal-tla.log",
}
REPORT_DIRECTORIES = (
    "coverage/backend",
    "test_reports",
    "polyweb-ui/coverage",
    "polyweb-ui/playwright-report",
    "polyweb-ui/test-results",
)
METADATA_KEYS = (
    "CI_REPO",
    "CI_COMMIT_SHA",
    "CI_COMMIT_BRANCH",
    "CI_PIPELINE_NUMBER",
    "CI_PIPELINE_URL",
    "CI_PIPELINE_STATUS",
    "CI_PIPELINE_RERUNS",
)
REPORT_SUFFIXES = {
    ".html",
    ".json",
    ".jsonl",
    ".md",
    ".txt",
    ".xml",
    ".csv",
    ".log",
    ".lcov",
    ".svg",
    ".css",
    ".js",
    ".png",
}
# Raw coverage.py data, kept so suites from separate pipelines can be combined.
COVERAGE_DATA = "coverage.sqlite"
COVERAGE_TABLES = {"coverage_schema", "meta", "file", "context", "line_bits", "arc", "tracer"}
# Vitest writes LCOV with a .info suffix; admit only this exact path.
UI_LCOV_PARTS = ("polyweb-ui", "coverage", "lcov.info")
_COMMON_PY_CONFIG = (".env.example", "alembic.ini", "pyproject.toml", "uv.lock")
_TREE_SPECS: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {
    "ui": (("polyweb-ui/",), frozenset()),
    "backend": (
        ("src/polyweb/", "tests/", "polyweb-provider-mock/"),
        frozenset(
            (*_COMMON_PY_CONFIG, "scripts/ci/backend_coverage.py", "scripts/ci/coverage.toml")
        ),
    ),
    "provider_mock": (("polyweb-provider-mock/", "src/polyweb/"), frozenset(_COMMON_PY_CONFIG)),
}


def is_valid_coverage_sqlite(path: Path) -> bool:
    """Return True when ``path`` is a SQLite DB matching coverage.py's table schema."""
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            rows = connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view', 'trigger')"
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    tables = {str(name) for (name,) in rows if not str(name).startswith("sqlite_")}
    return {"coverage_schema", "meta", "file"} <= tables <= COVERAGE_TABLES


def is_coverage_data(path: Path, relative: Path) -> bool:
    """Admit coverage/backend/<suite>/coverage.sqlite only with the coverage.py schema."""
    return (
        relative.parts[:2] == ("coverage", "backend")
        and len(relative.parts) == 4
        and relative.name == COVERAGE_DATA
        and is_valid_coverage_sqlite(path)
    )


def _git_index_path(root: Path) -> Path | None:
    dot_git = root / ".git"
    if dot_git.is_dir():
        git_dir = dot_git
    elif dot_git.is_file() and (text := dot_git.read_text(encoding="utf-8").strip()).startswith(
        "gitdir:"
    ):
        raw = Path(text.removeprefix("gitdir:").strip())
        git_dir = raw if raw.is_absolute() else (root / raw).resolve()
    else:
        return None
    index = git_dir / "index"
    return index if index.is_file() else None


def _read_index_entry(
    data: bytes, pos: int, version: int, prev: bytes
) -> tuple[str, int, str, bytes, int]:
    start = pos
    unpacked = struct.unpack(">10I20sH", data[pos : pos + 62])
    mode, sha1, flags = int(unpacked[6]), bytes(unpacked[10]), int(unpacked[11])
    pos += 64 if version >= 3 and (flags & 0x4000) else 62
    if version == 4:
        byte = data[pos]
        pos += 1
        strip = byte & 0x7F
        while byte & 0x80:
            byte = data[pos]
            pos += 1
            strip = ((strip + 1) << 7) | (byte & 0x7F)
        nul = data.index(b"\x00", pos)
        name_bytes = (prev[:-strip] if strip else prev) + data[pos:nul]
        pos = nul + 1
    else:
        nul = data.index(b"\x00", pos)
        name_bytes = data[pos:nul]
        pos = nul + 1 + ((8 - ((nul - start + 1) % 8)) % 8)
    return name_bytes.decode("utf-8", "surrogateescape"), mode, sha1.hex(), name_bytes, pos


def read_git_index(root: Path) -> dict[str, tuple[int, str]]:
    """Parse tracked (mode, blob_sha1) entries from .git/index without needing git."""
    index_path = _git_index_path(root)
    if index_path is None:
        return {}
    try:
        data = index_path.read_bytes()
        if len(data) < 12 or data[:4] != b"DIRC":
            return {}
        version, count = struct.unpack(">II", data[4:12])
        if version not in (2, 3, 4):
            return {}
        pos, prev = 12, b""
        entries: dict[str, tuple[int, str]] = {}
        for _ in range(count):
            name, mode, sha1_hex, prev, pos = _read_index_entry(data, pos, version, prev)
            entries[name] = (mode, sha1_hex)
    except (OSError, ValueError, IndexError, struct.error):
        return {}
    return entries


def tree_hashes(root: Path) -> dict[str, str]:
    """Deterministic SHA-256 content fingerprints of each CI test scope from .git/index."""
    entries = read_git_index(root)
    if not entries:
        return {}
    ordered = sorted(entries.items())
    hashes: dict[str, str] = {}
    for key, (prefixes, exact_files) in _TREE_SPECS.items():
        digest = hashlib.sha256()
        matched = False
        for path, (mode, sha1_hex) in ordered:
            if path in exact_files or path.startswith(prefixes):
                digest.update(f"{mode:o} {sha1_hex} {path}\n".encode("utf-8", "surrogateescape"))
                matched = True
        if matched:
            hashes[key] = digest.hexdigest()
    return hashes


def _check_limits(total: int, file_count: int, last_path: Path) -> None:
    mib = total / (1024 * 1024)
    if file_count > MAX_FILES:
        raise ValueError(
            f"Report files exceed the {MAX_FILES}-file limit "
            f"({file_count} files so far, {mib:.1f} MiB; stopped at {last_path.as_posix()})"
        )
    if total > MAX_BYTES:
        max_mib = MAX_BYTES // (1024 * 1024)
        raise ValueError(
            f"Report files exceed the {max_mib} MiB limit "
            f"({mib:.1f} MiB across {file_count} files; stopped at {last_path.as_posix()})"
        )


def report_files(root: Path, workflow: str) -> list[Path]:
    """Select report trees and this workflow's log, never caches or credentials."""
    candidates = [root / WORKFLOWS[workflow]]
    for name in REPORT_DIRECTORIES:
        directory = root / name
        if any(p.is_symlink() for p in (directory, *directory.parents)):
            continue
        if directory.is_dir():
            candidates.extend(directory.rglob("*"))
    files = []
    total = 0
    for path in sorted(candidates):
        if path.is_symlink() or not path.is_file():
            continue
        if any(p.is_symlink() for p in path.parents) or not path.resolve().is_relative_to(root):
            continue
        # A report directory must not accidentally archive an environment file or DB.
        relative = path.relative_to(root)
        if any(part.startswith(".") for part in relative.parts):
            continue
        if (
            path.suffix.lower() not in REPORT_SUFFIXES
            and relative.parts != UI_LCOV_PARTS
            and not is_coverage_data(path, relative)
        ):
            continue
        total += path.stat().st_size
        files.append(path)
        _check_limits(total, len(files), relative)
    return files


def make_bundle(root: Path, workflow: str, destination: Path) -> None:
    files = report_files(root, workflow)
    metadata: dict[str, object] = {key: os.environ.get(key, "") for key in METADATA_KEYS}
    metadata["workflow"] = workflow
    metadata["files"] = [str(path.relative_to(root)) for path in files]
    hashes = tree_hashes(root)
    if hashes:
        metadata["tree_hashes"] = hashes
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr("ci-metadata.json", json.dumps(metadata, indent=2) + "\n")
        for path in files:
            archive.write(path, path.relative_to(root))
    if destination.stat().st_size > MAX_BYTES:
        zip_mib = destination.stat().st_size / (1024 * 1024)
        raise ValueError(
            f"Report ZIP exceeds the {MAX_BYTES // (1024 * 1024)} MiB limit ({zip_mib:.1f} MiB)"
        )


# Variant of a workflow run, such as a matrix shard: part of the package version name.
VARIANT = re.compile(r"[a-z][a-z0-9-]{0,39}")


def package_owner() -> str:
    owner = os.environ.get("GITEA_PACKAGE_OWNER", OWNER).strip()
    if not owner or "/" in owner:
        raise ValueError("GITEA_PACKAGE_OWNER must be one non-empty path segment")
    return owner


@contextlib.contextmanager
def gitea_connection(timeout: float = 120) -> Generator[http.client.HTTPSConnection]:
    """Use the tailnet route with canonical SNI, full TLS checks, and no redirects."""
    context = ssl.create_default_context()
    # Docker step resolvers need not implement MagicDNS. Pin only the connection
    # address, equivalent to curl --resolve; certificate checks still use HOST.
    with (
        socket.create_connection((TAILNET_IP, 443), timeout=timeout) as tcp,
        context.wrap_socket(tcp, server_hostname=HOST) as tls,
    ):
        connection = http.client.HTTPSConnection(HOST, timeout=timeout, context=context)
        connection.sock = tls
        try:
            yield connection
        finally:
            connection.close()


def version_name(number: str, reruns: str, variant: str, now_ns: int) -> str:
    if not re.fullmatch(r"[0-9]+", number) or not re.fullmatch(r"[0-9]+", reruns):
        raise ValueError("CI pipeline number and rerun count must be numeric")
    if variant and not VARIANT.fullmatch(variant):
        raise ValueError("CI_ARTIFACT_VARIANT must be lowercase letters, digits and hyphens")
    return f"pipeline-{number}-r{reruns}-{variant + '-' if variant else ''}{now_ns}"


def publish(archive: Path, package: str, version: str, token: str) -> None:
    owner = package_owner()
    path = f"/api/packages/{owner}/generic/{package}/{version}/reports.zip"
    with gitea_connection() as connection:
        with archive.open("rb") as body:
            connection.request(
                "PUT",
                path,
                body=body,
                headers={
                    "Authorization": f"token {token}",
                    "Content-Type": "application/zip",
                    "Content-Length": str(archive.stat().st_size),
                },
            )
            response = connection.getresponse()
            status = response.status
            response.close()
        if status != 201:
            # Never print response bodies: a server could reflect credentials.
            raise RuntimeError(f"Gitea upload failed with HTTP {status}")
    with archive.open("rb") as body:
        digest = hashlib.file_digest(body, "sha256").hexdigest()
    print(f"Artifact: https://{HOST}{path}")
    print(f"Package: https://{HOST}/{owner}/-/packages/generic/{package}/{version}")
    print(f"ZIP: {archive.stat().st_size} bytes, SHA256 {digest}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", choices=WORKFLOWS)
    args = parser.parse_args()
    token = os.environ.pop("GITEA_UPLOAD_TOKEN", "").strip()
    if not token:
        raise ValueError("GITEA_UPLOAD_TOKEN is missing")
    version = version_name(
        os.environ.get("CI_PIPELINE_NUMBER", ""),
        os.environ.get("CI_PIPELINE_RERUNS", "0") or "0",
        os.environ.get("CI_ARTIFACT_VARIANT", "").strip(),
        time.time_ns(),
    )
    with tempfile.TemporaryDirectory(prefix="gitea-ci-") as directory:
        archive = Path(directory) / "reports.zip"
        make_bundle(Path.cwd().resolve(), args.workflow, archive)
        publish(archive, f"polyweb-{args.workflow}", version, token)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as exc:
        print(f"Artifact upload failed: {exc}", file=sys.stderr)
        sys.exit(1)
