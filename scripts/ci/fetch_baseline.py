#!/usr/bin/env python3
"""Fetch a shard's previous Stryker report from Gitea, for an incremental run.

    fetch_baseline.py <shard> <destination>

ui-mutation runs Stryker with incremental mode on: given the report of an earlier
run, Stryker retests only the mutants whose source or covering tests changed and
reuses the other results. Each shard's upload is a polyweb-ui-mutation package
version named pipeline-<n>-r<rerun>-<shard>-<timestamp> (upload_gitea.py,
CI_ARTIFACT_VARIANT). This script takes the newest version of the shard that holds
a report and writes that report to <destination>. Stryker's JSON report and its
incremental file share one format (mutation-testing-report-schema), so either
member serves.

Exit status 0 even when no baseline could be fetched (the reason is printed):
Stryker then retests every mutant and writes the first baseline, which is slower
but never wrong. A baseline never changes the score's meaning: Stryker diffs the
sources and tests itself. A run with UI_MUTATION_FULL=true skips this script and
retests everything.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import re
import sys
import tempfile
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import upload_gitea

PACKAGE = "polyweb-ui-mutation"
MEMBERS = (
    "polyweb-ui/coverage/stryker/{shard}/incremental.json",
    "polyweb-ui/coverage/stryker/{shard}/mutation.json",
)
# Uploads from before CI_ARTIFACT_VARIANT have no shard in the version name.
VERSION = re.compile(r"pipeline-\d+-r\d+-(?:(?P<variant>[a-z][a-z0-9-]*)-)?\d+")
VERSIONS_PER_PAGE = 50
MAX_DOWNLOADS = 6
MAX_REPORT_BYTES = 128 * 1024 * 1024
RANGE_TAIL_BYTES = 65536


class GiteaError(RuntimeError):
    pass


class _GiteaKeepAlive:
    """Reuse one tailnet TLS connection across HEAD/GET requests, reconnecting on drop."""

    def __init__(self, token: str) -> None:
        self._token, self._stack, self._conn = token, contextlib.ExitStack(), None

    def __enter__(self) -> _GiteaKeepAlive:
        return self

    def __exit__(self, *exc: object) -> None:
        self._reset()

    def _reset(self) -> None:
        self._stack.close()
        self._conn = None

    def request(
        self, method: str, path: str, headers: dict[str, str] | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        req_headers = {"Authorization": f"token {self._token}", **(headers or {})}
        limit = upload_gitea.MAX_BYTES
        for attempt in range(2):
            if self._conn is None:
                self._conn = self._stack.enter_context(upload_gitea.gitea_connection())
            try:
                self._conn.request(method, path, headers=req_headers)
                resp = self._conn.getresponse()
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                body = b"" if method == "HEAD" else resp.read(limit + 1)
                status, close = resp.status, bool(resp.will_close)
                resp.close()
                if close:
                    self._reset()
                if len(body) > limit:
                    raise GiteaError(f"Gitea {method} {path.split('?')[0]} exceeds {limit} bytes")
                return status, hdrs, body
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, OSError):
                self._reset()
                if attempt == 1:
                    raise
        raise GiteaError(f"Gitea {method} {path.split('?')[0]} failed")


class GiteaRangeReader(io.RawIOBase):
    """Seekable HTTP Range reader over a keep-alive Gitea connection for partial ZIP reads."""

    def __init__(
        self, client: _GiteaKeepAlive, path: str, size: int, tail_start: int, tail_buf: bytes
    ) -> None:
        self._client, self._path, self._size = client, path, size
        self._tail_start, self._tail_buf, self._pos = tail_start, tail_buf, 0

    @classmethod
    def open(cls, client: _GiteaKeepAlive, path: str) -> GiteaRangeReader | io.BytesIO:
        st, hdrs, _ = client.request("HEAD", path)
        raw_len = hdrs.get("content-length", "") if st == 200 else ""
        if st in (405, 501) or (st == 200 and not raw_len.isdigit()):
            st, _, body = client.request("GET", path)
            if st != 200:
                raise GiteaError(f"Gitea GET {path.split('?')[0]} failed with HTTP {st}")
            return io.BytesIO(body)
        if st != 200:
            raise GiteaError(f"Gitea HEAD {path.split('?')[0]} failed with HTTP {st}")
        size = int(raw_len)
        if size > upload_gitea.MAX_BYTES:
            raise GiteaError(
                f"Gitea HEAD {path.split('?')[0]} exceeds {upload_gitea.MAX_BYTES} bytes"
            )
        if size <= RANGE_TAIL_BYTES:
            st, _, body = client.request("GET", path)
            if st != 200:
                raise GiteaError(f"Gitea GET {path.split('?')[0]} failed with HTTP {st}")
            return io.BytesIO(body)
        tail_start = size - RANGE_TAIL_BYTES
        st, _, buf = client.request("GET", path, {"Range": f"bytes={tail_start}-{size - 1}"})
        if st == 206 and len(buf) == size - tail_start:
            return cls(client, path, size, tail_start, buf)
        if st == 200:
            return io.BytesIO(buf)
        raise GiteaError(f"Gitea GET {path.split('?')[0]} failed with HTTP {st}")

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._pos, io.SEEK_END: self._size}[whence]
        self._pos = max(0, min(self._size, base + offset))
        return self._pos

    def read(self, size: int = -1) -> bytes:
        if self._pos >= self._size or size == 0:
            return b""
        end = (
            self._size - 1
            if size is None or size < 0
            else min(self._size - 1, self._pos + size - 1)
        )
        if self._pos >= self._tail_start:
            rel = self._pos - self._tail_start
            chunk = self._tail_buf[rel : rel + (end - self._pos + 1)]
        else:
            st, _, chunk = self._client.request(
                "GET", self._path, {"Range": f"bytes={self._pos}-{end}"}
            )
            if st == 200:
                chunk = chunk[self._pos : end + 1]
            elif st != 206:
                raise GiteaError(
                    f"Gitea Range GET {self._path.split('?')[0]} failed with HTTP {st}"
                )
        self._pos += len(chunk)
        return chunk


def gitea_get(path: str, token: str, limit: int = upload_gitea.MAX_BYTES) -> bytes:
    """GET one Gitea path over the tailnet route; the body, at most ``limit`` bytes."""
    with upload_gitea.gitea_connection() as connection:
        connection.request("GET", path, headers={"Authorization": f"token {token}"})
        response = connection.getresponse()
        body = response.read(limit + 1)
        response.close()
    if response.status != 200:
        # Never print response bodies: a server could reflect credentials.
        raise GiteaError(f"Gitea GET {path.split('?')[0]} failed with HTTP {response.status}")
    if len(body) > limit:
        raise GiteaError(f"Gitea GET {path.split('?')[0]} exceeds {limit} bytes")
    return body


def candidate_versions(versions: list[dict[str, Any]], variant: str | None) -> list[str]:
    """Version names, newest first, that may hold this variant's report.

    A version without a variant may hold any; a workflow without variants passes None.
    """
    names = []
    for entry in versions:
        name = str(entry.get("version", ""))
        match = VERSION.fullmatch(name)
        if match and match.group("variant") in (variant, None):
            names.append(name)
    return names


def report_from_zip(archive: bytes, shard: str) -> bytes | None:
    """The shard's report from a reports.zip, or None when the run left none."""
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        names = set(bundle.namelist())
        for template in MEMBERS:
            member = template.format(shard=shard)
            if member not in names:
                continue
            if bundle.getinfo(member).file_size > MAX_REPORT_BYTES:
                raise GiteaError(f"{member} exceeds {MAX_REPORT_BYTES} bytes")
            report = bundle.read(member)
            data = json.loads(report)
            if not isinstance(data, dict) or "schemaVersion" not in data or "files" not in data:
                raise GiteaError(f"{member} is not a mutation testing report")
            return report
    return None


def _list_candidate_versions(
    package: str,
    variant: str | None,
    limit: int,
    fetch_json: Callable[[str], bytes],
) -> tuple[str, str, list[str]]:
    owner = quote(upload_gitea.package_owner(), safe="")
    quoted = quote(package, safe="")
    selected: list[str] = []
    seen: set[str] = set()
    max_pages = max(1, (limit + VERSIONS_PER_PAGE - 1) // VERSIONS_PER_PAGE + 1)
    for page in range(1, max_pages + 1):
        query = urlencode({"page": page, "limit": VERSIONS_PER_PAGE})
        versions = json.loads(fetch_json(f"/api/v1/packages/{owner}/generic/{quoted}?{query}"))
        if not isinstance(versions, list):
            raise GiteaError("Gitea version listing is not a list")
        for name in candidate_versions(versions, variant):
            if name not in seen:
                seen.add(name)
                selected.append(name)
                if len(selected) >= limit:
                    return owner, quoted, selected
        if len(versions) < VERSIONS_PER_PAGE:
            break
    return owner, quoted, selected


def archives(
    package: str, variant: str | None, token: str, get: Any = gitea_get, limit: int = MAX_DOWNLOADS
) -> Iterator[tuple[str, bytes]]:
    """(version, reports.zip) of the ``limit`` newest versions that may hold ``variant``."""
    owner, quoted, versions = _list_candidate_versions(
        package, variant, limit, lambda path: get(path, token)
    )
    for version in versions:
        path = f"/api/packages/{owner}/generic/{quoted}/{quote(version, safe='')}/reports.zip"
        yield version, get(path, token)


def archive_bundles(
    package: str, variant: str | None, token: str, get: Any = gitea_get, limit: int = MAX_DOWNLOADS
) -> Iterator[tuple[str, zipfile.ZipFile]]:
    """Yield (version, open ZipFile) using HTTP Range reads on live Gitea or bytes in tests."""
    if get is not gitea_get:
        for version, raw in archives(package, variant, token, get, limit):
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
                    yield version, bundle
            except zipfile.BadZipFile:
                continue
        return

    with _GiteaKeepAlive(token) as client:

        def fetch_page(path: str) -> bytes:
            status, _, body = client.request("GET", path)
            if status != 200:
                raise GiteaError(f"Gitea GET {path.split('?')[0]} failed with HTTP {status}")
            return body

        owner, quoted, versions = _list_candidate_versions(package, variant, limit, fetch_page)
        for version in versions:
            path = f"/api/packages/{owner}/generic/{quoted}/{quote(version, safe='')}/reports.zip"
            try:
                source = GiteaRangeReader.open(client, path)
                with zipfile.ZipFile(source) as bundle:
                    yield version, bundle
            except zipfile.BadZipFile:
                continue


def fetch(shard: str, destination: Path, token: str, get: Any = gitea_get) -> str | None:
    """Write the newest baseline for ``shard``; return its version, or None."""
    for version, archive in archives(PACKAGE, shard, token, get):
        report = report_from_zip(archive, shard)
        if report is None:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
            temporary.write(report)
        Path(temporary.name).replace(destination)
        return version
    return None


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not upload_gitea.VARIANT.fullmatch(argv[0]):
        print(__doc__, file=sys.stderr)
        return 2
    shard, destination = argv[0], Path(argv[1])
    token = os.environ.pop("GITEA_DOWNLOAD_TOKEN", "").strip()
    if not token:
        print("No baseline (GITEA_DOWNLOAD_TOKEN is missing); Stryker will retest every mutant.")
        return 0
    try:
        version = fetch(shard, destination, token)
    except (GiteaError, OSError, ValueError, zipfile.BadZipFile) as error:
        print(f"No baseline ({error}); Stryker will retest every mutant.")
        return 0
    if version is None:
        print(f"No earlier {shard} report in {PACKAGE}; Stryker will retest every mutant.")
    else:
        print(f"Baseline for {shard}: {PACKAGE} {version} -> {destination}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
