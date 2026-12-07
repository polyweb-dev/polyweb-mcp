#!/usr/bin/env python3
"""Restore mutmut's state from the newest api-mutation upload, for an incremental run.

    fetch_mutmut_baseline.py <mutants-dir>

Run from the repository root before `mutmut run`. Each api-mutation upload (package
polyweb-api-mutation) carries test_reports/mutation/mutmut-baseline.json, written by
mutmut_report.py (format in mutmut_baseline.py). This script takes the newest upload that
has one and writes its mutmut-stats.json and .meta files into <mutants-dir>. mutmut then
regenerates every mutant from the checkout and retests only mutants of functions whose
source or covering tests changed.

Exit status 0 even when no baseline could be restored (the reason is printed): mutmut
then tests every mutant and the run publishes the first baseline, slower but never
wrong. With API_MUTATION_FULL=true nothing is fetched. mutmut cannot see changes to
dependencies (uv.lock), pyproject.toml or conftest.py in what it retests; force a full
run after one.
"""

from __future__ import annotations

import io
import json
import os
import sys
import zipfile
from pathlib import Path
from typing import Any

import fetch_baseline
import mutmut_baseline

PACKAGE = "polyweb-api-mutation"
MEMBER = f"test_reports/mutation/{mutmut_baseline.FILE_NAME}"
FALLBACK = "mutmut will test every mutant."


def baseline_from_zip(archive: bytes) -> dict[str, Any] | None:
    """The checked baseline in a reports.zip, or None when that run left none."""
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        if MEMBER not in bundle.namelist():
            return None
        if bundle.getinfo(MEMBER).file_size > fetch_baseline.MAX_REPORT_BYTES:
            raise mutmut_baseline.BaselineError(
                f"{MEMBER} exceeds {fetch_baseline.MAX_REPORT_BYTES} bytes"
            )
        return mutmut_baseline.parse(json.loads(bundle.read(MEMBER)))


def fetch(
    mutants_dir: Path, repo_root: Path, token: str, get: Any = None
) -> tuple[str, int] | None:
    """Restore the newest baseline; (its version, .meta files restored), or None."""
    found = fetch_baseline.newest(
        PACKAGE, None, baseline_from_zip, token, get or fetch_baseline.gitea_get
    )
    if found is None:
        return None
    version, baseline = found
    return version, mutmut_baseline.unpack(baseline, mutants_dir, repo_root)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    token = os.environ.pop("GITEA_DOWNLOAD_TOKEN", "").strip()
    if os.environ.get("API_MUTATION_FULL", "").strip() == "true":
        print(f"API_MUTATION_FULL=true: no baseline, {FALLBACK}")
        return 0
    if not token:
        print(f"No baseline (GITEA_DOWNLOAD_TOKEN is missing); {FALLBACK}")
        return 0
    try:
        restored = fetch(Path(argv[0]), Path.cwd(), token)
    except (fetch_baseline.GiteaError, OSError, ValueError, zipfile.BadZipFile) as error:
        print(f"No baseline ({error}); {FALLBACK}")
        return 0
    if restored is None:
        print(f"No earlier upload in {PACKAGE} has a {MEMBER}; {FALLBACK}")
    else:
        version, count = restored
        print(f"Baseline: {PACKAGE} {version}, mutmut state of {count} source files -> {argv[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
