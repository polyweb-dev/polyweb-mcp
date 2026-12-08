#!/usr/bin/env python3
"""Verify that pyproject.toml, polyweb-ui, polyweb-docs, and optional Git tag share one SemVer."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SEMVER_RE = re.compile(
    r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


def read_versions(root: Path) -> dict[str, str]:
    """Read declared product versions from every synchronized manifest."""

    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    py_version = str(pyproject["project"]["version"])
    ui_pkg = json.loads((root / "polyweb-ui/package.json").read_text(encoding="utf-8"))
    docs_pkg = json.loads((root / "polyweb-docs/package.json").read_text(encoding="utf-8"))
    return {
        "pyproject.toml": py_version,
        "polyweb-ui/package.json": str(ui_pkg["version"]),
        "polyweb-docs/package.json": str(docs_pkg["version"]),
    }


def _release_slug(version: str) -> str:
    normalized = version.removeprefix("v")
    return "v" + re.sub(r"[^0-9A-Za-z]+", "-", normalized).strip("-").lower()


def check_version_sync(root: Path, *, expected_tag: str | None = None) -> list[str]:
    """Return a list of version synchronization errors (empty means clean)."""

    versions = read_versions(root)
    errors: list[str] = []
    for label, value in versions.items():
        if not SEMVER_RE.fullmatch(value):
            errors.append(f"{label}: {value!r} is not a valid SemVer 2.0.0 version")
    canonical = versions["pyproject.toml"]
    for label, value in versions.items():
        if value != canonical:
            errors.append(
                f"{label} declares {value!r}, expected {canonical!r} (from pyproject.toml)"
            )
    if expected_tag is not None:
        tag_version = expected_tag.removeprefix("v")
        if not expected_tag.startswith("v"):
            errors.append(f"release tag {expected_tag!r} must start with 'v'")
        elif tag_version != canonical:
            errors.append(
                f"release tag {expected_tag!r} does not match pyproject.toml version {canonical!r}"
            )
        else:
            notes_path = (
                root / "polyweb-docs/src/content/docs/releases" / f"{_release_slug(tag_version)}.md"
            )
            if not notes_path.is_file():
                errors.append(
                    f"missing release notes page for tag {expected_tag}: "
                    f"{notes_path.relative_to(root).as_posix()}"
                )
    return errors


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--tag", default=None, help="optional release Git tag (e.g. v0.1.0-beta.1)")
    args = parser.parse_args(argv)
    errors = check_version_sync(args.root, expected_tag=args.tag)
    if errors:
        for err in errors:
            print(f"version-sync: {err}", file=sys.stderr)
        return 1
    versions = read_versions(args.root)
    print(f"version-sync: ok ({versions['pyproject.toml']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
