#!/usr/bin/env python3
"""Restore mutmut's state from an earlier api-mutation upload, for an incremental run.

    fetch_mutmut_baseline.py <mutants-dir>

Run from the repository root before `mutmut run`. Each api-mutation upload (package
polyweb-api-mutation) carries test_reports/mutation/mutmut-baseline.json, written by
mutmut_report.py (format in mutmut_baseline.py), and ci-metadata.json with the branch
of its run. This script restores the newest baseline of the same branch (CI_COMMIT_BRANCH),
else the newest of main, among the MAX_SCANNED newest uploads; a run on main takes main
baselines only. mutmut then regenerates every mutant from the checkout and retests only
mutants of functions whose source or covering test files changed.

What the run starts from is recorded in <mutants-dir>/mutmut-baseline-source.json for
the report. Exit status 0 even when no baseline could be restored (the reason is
printed and recorded): mutmut then tests every mutant, slower but never wrong. With
API_MUTATION_FULL=true nothing is fetched.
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
MAIN = "main"
# Uploads scanned for a baseline of this branch or of main. Parallel PR runs push main's
# baseline down the listing; each upload is a few MB.
MAX_SCANNED = 25
FALLBACK = "mutmut will test every mutant."


def branch_and_baseline(version: str, archive: bytes) -> tuple[str, bytes] | None:
    """(branch of the run, its baseline JSON) from a reports.zip; None without a baseline."""
    with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
        names = bundle.namelist()
        if MEMBER not in names:
            return None
        limit = fetch_baseline.MAX_REPORT_BYTES
        if bundle.getinfo(MEMBER).file_size > limit:
            raise mutmut_baseline.BaselineError(f"{version}: {MEMBER} exceeds {limit} bytes")
        metadata = (
            json.loads(bundle.read("ci-metadata.json")) if "ci-metadata.json" in names else {}
        )
        branch = metadata.get("CI_COMMIT_BRANCH") if isinstance(metadata, dict) else None
        return str(branch or ""), bundle.read(MEMBER)


def fetch(
    mutants_dir: Path,
    repo_root: Path,
    branch: str,
    token: str,
    get: Any = fetch_baseline.gitea_get,
) -> tuple[str, str, int] | None:
    """Restore the preferred baseline; (version, its branch, .meta files restored), or None."""
    from_main = None
    chosen = None
    for version, archive in fetch_baseline.archives(PACKAGE, None, token, get, MAX_SCANNED):
        found = branch_and_baseline(version, archive)
        if found is None:
            continue
        if found[0] == branch:
            chosen = (version, *found)
            break
        if found[0] == MAIN and from_main is None:
            from_main = (version, *found)
    chosen = chosen or from_main
    if chosen is None:
        return None
    version, run_branch, content = chosen
    return version, run_branch, mutmut_baseline.unpack(json.loads(content), mutants_dir, repo_root)


def restore(mutants_dir: Path, token: str, branch: str) -> dict[str, Any]:
    """Restore a baseline unless told not to; the record of what the run starts from."""
    if os.environ.get("API_MUTATION_FULL", "").strip() == "true":
        return {"baseline": None, "reason": "API_MUTATION_FULL=true"}
    if not token:
        return {"baseline": None, "reason": "GITEA_DOWNLOAD_TOKEN is missing"}
    try:
        restored = fetch(mutants_dir, Path.cwd(), branch, token)
    except (fetch_baseline.GiteaError, OSError, ValueError, zipfile.BadZipFile) as error:
        return {"baseline": None, "reason": str(error)}
    if restored is None:
        reason = f"no baseline of {branch} or {MAIN} in the {MAX_SCANNED} newest {PACKAGE} uploads"
        return {"baseline": None, "reason": reason}
    version, run_branch, count = restored
    return {"baseline": version, "branch": run_branch, "files": count}


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    mutants_dir = Path(argv[0])
    token = os.environ.pop("GITEA_DOWNLOAD_TOKEN", "").strip()
    branch = os.environ.get("CI_COMMIT_BRANCH", "").strip() or MAIN
    record = restore(mutants_dir, token, branch)
    try:
        mutants_dir.mkdir(parents=True, exist_ok=True)
        (mutants_dir / mutmut_baseline.SOURCE_RECORD).write_text(json.dumps(record))
    except OSError as error:
        print(f"Could not record the baseline source ({error}); the report will say unknown.")
    line = mutmut_baseline.describe(record)
    print(line if record["baseline"] else f"{line}; {FALLBACK}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
