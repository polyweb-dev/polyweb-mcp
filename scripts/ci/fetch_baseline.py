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

import io
import json
import os
import re
import sys
import tempfile
import zipfile
from collections.abc import Callable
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


class GiteaError(RuntimeError):
    pass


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


def newest[T](
    package: str,
    variant: str | None,
    extract: Callable[[bytes], T | None],
    token: str,
    get: Any = gitea_get,
) -> tuple[str, T] | None:
    """(version, what ``extract`` found in its reports.zip) of the newest version where it
    found something, among the MAX_DOWNLOADS newest candidates; None when none had it."""
    owner = quote(upload_gitea.package_owner(), safe="")
    quoted = quote(package, safe="")
    query = urlencode({"page": 1, "limit": VERSIONS_PER_PAGE})
    versions = json.loads(get(f"/api/v1/packages/{owner}/generic/{quoted}?{query}", token))
    if not isinstance(versions, list):
        raise GiteaError("Gitea version listing is not a list")
    for version in candidate_versions(versions, variant)[:MAX_DOWNLOADS]:
        archive = get(
            f"/api/packages/{owner}/generic/{quoted}/{quote(version, safe='')}/reports.zip",
            token,
        )
        found = extract(archive)
        if found is not None:
            return version, found
    return None


def fetch(shard: str, destination: Path, token: str, get: Any = gitea_get) -> str | None:
    """Write the newest baseline for ``shard``; return its version, or None."""
    found = newest(PACKAGE, shard, lambda archive: report_from_zip(archive, shard), token, get)
    if found is None:
        return None
    version, report = found
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
        temporary.write(report)
    Path(temporary.name).replace(destination)
    return version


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
