#!/usr/bin/env python3
"""Verify an assembled multi-version Starlight docs tree before GitHub Pages deploy."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path

HREF_RE = re.compile(r'(?:href|src)="(/[^"]*)"')


def check_docs_bundle(site_dir: Path) -> list[str]:
    """Validate `/versions.json`, `/releases/`, and version-scoped links/assets."""

    errors: list[str] = []
    index_path = site_dir / "versions.json"
    if not index_path.is_file():
        return [f"missing versions index: {index_path}"]
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        return [f"invalid versions.json: {error}"]

    entries = data.get("versions")
    if not isinstance(entries, list) or not entries:
        return ["versions.json must contain a non-empty 'versions' list"]

    releases_dir = site_dir / "releases"
    if not (releases_dir / "index.html").is_file():
        errors.append("missing site-wide release notes index at /releases/index.html")

    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("base"), str):
            errors.append(f"malformed version entry: {entry!r}")
            continue
        base = str(entry["base"])
        if not base.startswith("/") or not base.endswith("/"):
            errors.append(f"version base must start and end with '/': {base!r}")
            continue
        rel = base.lstrip("/")
        target_dir = site_dir / rel if rel else site_dir
        if not (target_dir / "index.html").is_file():
            errors.append(f"missing index.html for version set {base!r} at {target_dir}")
            continue
        if rel:
            _check_scoped_links(target_dir, base, errors)
    return errors


def _check_scoped_links(target_dir: Path, base: str, errors: list[str]) -> None:
    allowed_shared_prefixes = ("/releases/", "/versions.json", "/favicon")
    for html_file in sorted(target_dir.rglob("*.html")):
        text = html_file.read_text(encoding="utf-8", errors="ignore")
        for match in HREF_RE.finditer(text):
            href = match.group(1)
            if href.startswith("//"):
                continue
            if href.startswith(base) or href.startswith(allowed_shared_prefixes):
                continue
            # Allow deliberate cross-version switcher links pointing at other version roots.
            if href in {"/", "/beta/", "/nightly/"} or href.startswith("/versions/"):
                continue
            errors.append(
                f"{html_file.relative_to(target_dir)}: link {href!r} escapes version base {base!r}"
            )
            break


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site_dir", type=Path, help="assembled GitHub Pages output directory")
    args = parser.parse_args(argv)
    errors = check_docs_bundle(args.site_dir)
    if errors:
        for err in errors:
            print(f"check-docs-bundle: {err}", file=sys.stderr)
        return 1
    print(f"check-docs-bundle: ok ({args.site_dir})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
