"""mutmut's state between api-mutation runs, packed into one report file.

mutmut (3.10) keeps what it learned in mutants/: mutmut-stats.json (which tests cover
which function, test durations, test file and config hashes) and one <source>.py.meta
per mutated source file (each mutant's exit code and each function's source hash).
Given both, `mutmut run` regenerates the mutated sources from the checkout, compares
each function's hash with the .meta, and retests only the mutants of changed functions
and of functions whose covering tests changed; every other verdict is kept.

The baseline is those files and nothing else: never the mutated sources, so mutmut
always rebuilds them (and their hashes) from the sources being tested. It is one JSON
file because the Gitea uploader takes report suffixes only (.meta is not one):

    {"schema_version": 1, "stats": {...}, "meta": {"src/polyweb/x.py.meta": {...}}}
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

SCHEMA_VERSION = 1
FILE_NAME = "mutmut-baseline.json"
STATS = "mutmut-stats.json"
META_SUFFIX = ".py.meta"
# What a run started from, written by fetch_mutmut_baseline.py into mutants/ for the report:
# {"baseline": <version>, "branch": ..., "files": n} or {"baseline": null, "reason": ...}.
SOURCE_RECORD = "mutmut-baseline-source.json"
# pytest's exit code when SIGINT (mutmut's time budget) stopped it: not a verdict.
INTERRUPTED = 2


class BaselineError(ValueError):
    pass


def pack(mutants_dir: Path, mutated: Callable[[str], bool]) -> dict[str, Any] | None:
    """The baseline of a finished (or stopped) run; None before mutmut saved its stats.

    ``mutated`` says whether mutmut still mutates a source path: the .meta of a file
    that do_not_mutate (or source_paths) now leaves out is stale and stays out.
    """
    stats = mutants_dir / STATS
    if not stats.is_file():
        return None
    meta = {}
    for path in sorted(mutants_dir.rglob(f"*{META_SUFFIX}")):
        key = path.relative_to(mutants_dir).as_posix()
        if not mutated(key.removesuffix(".meta")):
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        codes = data["exit_code_by_key"]
        data["exit_code_by_key"] = {k: None if v == INTERRUPTED else v for k, v in codes.items()}
        meta[key] = data
    stats_data = json.loads(stats.read_text(encoding="utf-8"))
    return {"schema_version": SCHEMA_VERSION, "stats": stats_data, "meta": meta}


def describe(record: dict[str, Any]) -> str:
    """One line on what a run started from, for the step log and the report."""
    if record.get("baseline") is None:
        return f"Full run, no baseline ({record.get('reason')})"
    return (
        f"Incremental run from {record['baseline']} ({record.get('branch')}), "
        f"mutmut state of {record.get('files')} source files"
    )


def _meta_key(key: object) -> PurePosixPath:
    """A .meta path relative to mutants/, or BaselineError."""
    if not isinstance(key, str) or "\\" in key or not key.endswith(META_SUFFIX):
        raise BaselineError(f"not a .meta path: {key!r}")
    path = PurePosixPath(key)
    if path.is_absolute() or any(part in ("", ".", "..") or part[0] == "." for part in path.parts):
        raise BaselineError(f"unsafe .meta path: {key!r}")
    return path


def parse(data: object) -> dict[str, Any]:
    """Check a downloaded baseline; return it unchanged, or raise BaselineError."""
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise BaselineError(f"not a schema {SCHEMA_VERSION} mutmut baseline")
    stats, meta = data.get("stats"), data.get("meta")
    if not isinstance(stats, dict) or "tests_by_mangled_function_name" not in stats:
        raise BaselineError("baseline has no mutmut stats")
    if not isinstance(meta, dict):
        raise BaselineError("baseline has no .meta map")
    for key, value in meta.items():
        _meta_key(key)
        if not isinstance(value, dict) or not isinstance(value.get("exit_code_by_key"), dict):
            raise BaselineError(f"{key} has no exit codes")
    return data


def unpack(data: object, mutants_dir: Path, repo_root: Path) -> int:
    """Write a baseline into mutants_dir; return how many .meta files it restored.

    A .meta whose source is gone from the checkout stays out: mutmut would never update
    it, and the report would count a deleted file. Everything is checked before the
    first write, and stats go last, so stats on disk mean the .meta files are complete.
    """
    baseline = parse(data)
    root = repo_root.resolve()
    restore = {}
    for key, value in baseline["meta"].items():
        source = root / str(_meta_key(key)).removesuffix(".meta")
        if source.is_file() and source.resolve().is_relative_to(root):
            restore[key] = value
    for key, value in restore.items():
        path = mutants_dir / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
    mutants_dir.mkdir(parents=True, exist_ok=True)
    (mutants_dir / STATS).write_text(json.dumps(baseline["stats"]), encoding="utf-8")
    return len(restore)
