#!/usr/bin/env python3
"""IntelliCI Milestone 2 sharding, quarantine, serial-lane, and fail-fast ordering helper.

Pure-stdlib CI helper: decodes IntelliCI env vars (fail-open on bad input) and emits
shell-safe per-line arguments for Behave, pytest, and Playwright (no-op when unset).
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import re
import sys
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

_B64_RE = re.compile(r"^[A-Za-z0-9_-]+=*$")
_REGEX_META_RE = re.compile(r"([.^$*+?{}\[\]\\|()])")


def _log(msg: str) -> None:
    print(f"intellici_shard: {msg}", file=sys.stderr)


def _dedupe(items: Sequence[str]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(c for r in items if (c := r.replace("\r", " ").replace("\n", " ").strip()))
    )


def decode_b64_list(raw: str, env_name: str) -> tuple[str, ...]:
    """Decode unpadded URL-safe base64 UTF-8 JSON string array; fail-open on bad input."""
    text = raw.strip()
    if not text:
        return ()
    if not _B64_RE.fullmatch(text):
        _log(f"ignoring invalid base64url in {env_name}")
        return ()
    try:
        padded = text + "=" * (-len(text) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        _log(f"ignoring malformed payload in {env_name}")
        return ()
    if not isinstance(payload, list) or any(not isinstance(x, str) for x in payload):
        _log(f"ignoring non-string-list payload in {env_name}")
        return ()
    return _dedupe(payload)


def _load_list(env: Mapping[str, str], b64_key: str, *csv_keys: str) -> tuple[str, ...]:
    if raw_b64 := env.get(b64_key, "").strip():
        return decode_b64_list(raw_b64, b64_key)
    for key in csv_keys:
        if raw := env.get(key, "").strip():
            return _dedupe(raw.split(","))
    return ()


def _parse_shard_bounds(env: Mapping[str, str]) -> tuple[int, int]:
    raw_t, raw_i = env.get("SHARD_TOTAL", "").strip(), env.get("SHARD_INDEX", "").strip()
    if not raw_t:
        if raw_i and raw_i != "1":
            _log(f"SHARD_INDEX={raw_i!r} ignored without SHARD_TOTAL")
        return 1, 1
    total = int(raw_t) if raw_t.isdigit() and int(raw_t) >= 1 else None
    if total is None or (total == 1 and raw_i and raw_i != "1"):
        _log(f"ignoring invalid SHARD_TOTAL={raw_t!r} / SHARD_INDEX={raw_i!r}")
        return 1, 1
    if total == 1:
        return 1, 1
    if raw_i.isdigit() and 1 <= int(raw_i) <= total:
        return int(raw_i), total
    _log(f"invalid SHARD_INDEX={raw_i!r} for SHARD_TOTAL={total}; disabling sharding")
    return 1, 1


@dataclass(frozen=True)
class IntelliCIConfig:
    shard_index: int = 1
    shard_total: int = 1
    shard_tests: tuple[str, ...] = ()
    quarantine_tests: tuple[str, ...] = ()
    priority_tests: tuple[str, ...] = ()
    serial_tests: tuple[str, ...] = ()
    playwright_workers: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> IntelliCIConfig:
        src = os.environ if env is None else env
        idx, total = _parse_shard_bounds(src)
        return cls(
            shard_index=idx,
            shard_total=total,
            shard_tests=_load_list(src, "SHARD_TESTS_B64", "SHARD_TESTS"),
            quarantine_tests=_load_list(
                src,
                "INTELLICI_QUARANTINE_TESTS_B64",
                "INTELLICI_QUARANTINE_TESTS",
                "QUARANTINE_TESTS",
            ),
            priority_tests=_load_list(src, "INTELLICI_PRIORITY_TESTS_B64"),
            serial_tests=_load_list(src, "INTELLICI_SERIAL_TESTS_B64"),
            playwright_workers=src.get("PLAYWRIGHT_WORKERS", "").strip(),
        )

    @property
    def has_overrides(self) -> bool:
        return self.shard_total > 1 or bool(
            self.shard_tests or self.quarantine_tests or self.priority_tests or self.serial_tests
        )


@dataclass(frozen=True)
class SelectionResult:
    selected: tuple[str, ...]
    quarantined: tuple[str, ...]
    used_hash_fallback: bool = False


def crc32_shard(name: str, shard_total: int) -> int:
    """Return 1-based deterministic CRC32 shard index matching Go crc32.ChecksumIEEE."""
    return (zlib.crc32(name.encode("utf-8")) & 0xFFFFFFFF) % shard_total + 1


def escape_regex(text: str) -> str:
    """Escape regex metacharacters cleanly for Python `re` and JS `RegExp /u`."""
    return _REGEX_META_RE.sub(r"\\\1", text)


def _filter_matching(items: Sequence[str], targets: Sequence[str]) -> list[str]:
    if not targets:
        return []
    exact, leaf = set(targets), {t for t in targets if "::" not in t and "/" not in t}
    return [n for n in items if n in exact or ("::" in n and n.rsplit("::", 1)[-1] in leaf)]


def order_priority(items: Sequence[str], priority_tests: Sequence[str]) -> list[str]:
    """Place priority tests first in exact priority order, preserving remaining order."""
    if not priority_tests or not items:
        return list(items)
    exact = {n: i for i, n in enumerate(priority_tests)}
    leaf = {n: i for i, n in enumerate(priority_tests) if "::" not in n and "/" not in n}
    default = len(priority_tests)
    return sorted(
        items,
        key=lambda n: (
            exact[n]
            if n in exact
            else (leaf.get(n.rsplit("::", 1)[-1], default) if "::" in n else default)
        ),
    )


def select_tests(
    discovered: Sequence[str], config: IntelliCIConfig, *, exclude_quarantine: bool = False
) -> SelectionResult:
    """Apply deterministic sharding, quarantine filtering, and failure-first ordering."""
    items, used_fallback = list(_dedupe(discovered)), False
    if config.shard_total <= 1:
        chosen = items
    elif not config.shard_tests:
        chosen = [n for n in items if crc32_shard(n, config.shard_total) == config.shard_index]
    else:
        matched = _filter_matching(items, config.shard_tests)
        _log(
            f"shard {config.shard_index}/{config.shard_total} matched "
            f"{len(matched)}/{len(config.shard_tests)} assigned tests from {len(items)} discovered"
        )
        if matched or not items:
            chosen = matched
        else:
            _log(
                f"shard {config.shard_index}/{config.shard_total}: 0 matched; falling back to CRC32"
            )
            chosen = [n for n in items if crc32_shard(n, config.shard_total) == config.shard_index]
            used_fallback = True
    quarantined = _filter_matching(chosen, config.quarantine_tests)
    if exclude_quarantine and quarantined:
        q_set = set(quarantined)
        chosen = [n for n in chosen if n not in q_set]
        _log(f"excluded {len(quarantined)} quarantined test(s)")
    return SelectionResult(
        tuple(order_priority(chosen, config.priority_tests)), tuple(quarantined), used_fallback
    )


def format_status(config: IntelliCIConfig) -> str:
    """Return a single-line summary of active IntelliCI overrides."""
    if not config.has_overrides and not config.playwright_workers:
        return "IntelliCI overrides: none"
    extra = f" playwright_workers={config.playwright_workers}" if config.playwright_workers else ""
    return (
        f"IntelliCI overrides: shard={config.shard_index}/{config.shard_total} "
        f"assigned={len(config.shard_tests)} priority={len(config.priority_tests)} "
        f"quarantine={len(config.quarantine_tests)} serial={len(config.serial_tests)}{extra}"
    )


def _select_direct(config: IntelliCIConfig, *, exclude_quarantine: bool) -> tuple[str, ...]:
    direct = IntelliCIConfig(
        quarantine_tests=config.quarantine_tests, priority_tests=config.priority_tests
    )
    return select_tests(config.shard_tests, direct, exclude_quarantine=exclude_quarantine).selected


def _behave_regex(names: Sequence[str], *, exclude: bool = False) -> list[str]:
    if not names:
        return [] if exclude else ["--name", r"^(?!)$"]
    alt = "|".join(escape_regex(n) for n in names)
    return ["--name", rf"^(?!(?:{alt})\s*$).*$" if exclude else rf"^(?:{alt})\s*$"]


def build_behave_args(
    config: IntelliCIConfig,
    discovered: Sequence[str] | None = None,
    *,
    exclude_quarantine: bool = True,
) -> list[str]:
    """Build safe Behave `--name` filter args; returns [] when no filter is active."""
    active_q = exclude_quarantine and bool(config.quarantine_tests)
    if config.shard_total <= 1 and not active_q:
        return []
    if discovered is not None:
        res = select_tests(discovered, config, exclude_quarantine=exclude_quarantine)
        return (
            _behave_regex(res.selected)
            if config.shard_total > 1
            else _behave_regex(res.quarantined, exclude=True)
        )
    if config.shard_total > 1 and config.shard_tests:
        return _behave_regex(_select_direct(config, exclude_quarantine=exclude_quarantine))
    if config.shard_total > 1:
        _log("behave-args needs --discovered for hash sharding without SHARD_TESTS_B64")
    return _behave_regex(config.quarantine_tests, exclude=True) if active_q else []


def build_pytest_args(
    config: IntelliCIConfig,
    discovered: Sequence[str] | None = None,
    *,
    exclude_quarantine: bool = True,
) -> list[str]:
    """Build safe pytest target/filter args; returns [] when no override is active."""
    active_q = exclude_quarantine and bool(config.quarantine_tests)
    if config.shard_total <= 1 and not config.priority_tests and not active_q:
        return []
    if discovered is not None:
        cleaned = [ln.strip() for ln in discovered if ln.strip()]
        nodeids = [ln for ln in cleaned if "::" in ln and not ln.startswith(("=", "-"))] or cleaned
        res = select_tests(nodeids, config, exclude_quarantine=exclude_quarantine)
        prio_hit = bool(_filter_matching(res.selected, config.priority_tests))
        _log(
            f"pytest selected {len(res.selected)}/{len(nodeids)} tests "
            f"(priority={len(config.priority_tests)}, quarantined={len(res.quarantined)})"
        )
        if (
            config.shard_total <= 1
            and not (exclude_quarantine and res.quarantined)
            and not prio_hit
        ):
            return []
        return list(res.selected)
    if config.shard_total > 1 and config.shard_tests:
        return list(_select_direct(config, exclude_quarantine=exclude_quarantine))
    if not active_q:
        return []
    args = [tok for t in config.quarantine_tests if "::" in t for tok in ("--deselect", t)]
    if bare := [t for t in config.quarantine_tests if "::" not in t]:
        args.extend(["-k", "not (" + " or ".join(bare) + ")"])
    return args


def _join_invert(base: str, names: Sequence[str]) -> str:
    parts = ([f"(?:{base})"] if base else []) + (
        ["(?:" + "|".join(escape_regex(n) for n in names) + ")"] if names else []
    )
    return "|".join(parts)


def _join_include(base: str, names: Sequence[str]) -> str:
    alt = "|".join(escape_regex(n) for n in names)
    return f"(?=.*(?:{base}))(?=.*(?:{alt}))" if base else f"(?:{alt})"


def _pw_intellici_serial(
    config: IntelliCIConfig, base_grep: str, base_invert: str, exclude_q: bool
) -> list[str]:
    q_set = set(config.quarantine_tests) if exclude_q else set()
    assigned = set(config.shard_tests) if config.shard_total > 1 and config.shard_tests else None
    names = [
        n for n in config.serial_tests if n not in q_set and (assigned is None or n in assigned)
    ]
    if not names:
        return []
    args = ["--grep", _join_include(base_grep, names)]
    if inv := _join_invert(base_invert, config.quarantine_tests if exclude_q else ()):
        args.extend(["--grep-invert", inv])
    if config.shard_total > 1 and not config.shard_tests:
        args.append(f"--shard={config.shard_index}/{config.shard_total}")
    return args


def build_playwright_args(
    config: IntelliCIConfig,
    *,
    lane: str = "parallel",
    base_grep: str = "",
    base_grep_invert: str = "",
    exclude_quarantine: bool = True,
) -> list[str]:
    """Build safe Playwright `--grep` / `--grep-invert` / `--shard` args per lane."""
    if config.has_overrides or config.playwright_workers:
        _log(
            f"playwright lane={lane} workers={config.playwright_workers or 'default'} "
            f"shard={config.shard_index}/{config.shard_total} "
            f"serial={len(config.serial_tests)} quarantine={len(config.quarantine_tests)}"
        )
    if lane == "intellici-serial":
        return _pw_intellici_serial(config, base_grep, base_grep_invert, exclude_quarantine)
    inv_names = list(config.quarantine_tests) if exclude_quarantine else []
    if lane == "parallel":
        inv_names.extend(config.serial_tests)
    inv_names = list(dict.fromkeys(inv_names))
    shard_active = config.shard_total > 1
    if not shard_active and not inv_names:
        return []
    args: list[str] = []
    if shard_active and config.shard_tests:
        args.extend(["--grep", _join_include(base_grep, config.shard_tests)])
    elif base_grep:
        args.extend(["--grep", base_grep])
    if inv := _join_invert(base_grep_invert, inv_names):
        args.extend(["--grep-invert", inv])
    if shard_active and not config.shard_tests:
        args.append(f"--shard={config.shard_index}/{config.shard_total}")
    if shard_active:
        args.append("--pass-with-no-tests")
    return args


def _read_discovered(source: str | None) -> list[str] | None:
    if source is None:
        return None
    return (
        str(sys.stdin.read()).splitlines()
        if source == "-"
        else Path(source).read_text("utf-8").splitlines()
    )


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    sel = sub.add_parser("select")
    sel.add_argument("--discovered", required=True)
    sel.add_argument("--exclude-quarantine", action="store_true")
    sel.add_argument("--only-quarantine", action="store_true")
    for name in ("behave-args", "pytest-args"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--discovered")
        cmd.add_argument(
            "--exclude-quarantine", action=argparse.BooleanOptionalAction, default=True
        )
    pw = sub.add_parser("playwright-args")
    pw.add_argument(
        "--lane", choices=("parallel", "serial", "intellici-serial"), default="parallel"
    )
    pw.add_argument("--base-grep", default="")
    pw.add_argument("--base-grep-invert", default="")
    pw.add_argument("--exclude-quarantine", action=argparse.BooleanOptionalAction, default=True)

    args, config = parser.parse_args(argv), IntelliCIConfig.from_env(env)
    if args.command == "status":
        print(format_status(config))
        return 0
    if args.command == "select":
        res = select_tests(
            _read_discovered(args.discovered) or [],
            config,
            exclude_quarantine=args.exclude_quarantine,
        )
        out = list(res.quarantined if args.only_quarantine else res.selected)
    elif args.command == "behave-args":
        out = build_behave_args(
            config, _read_discovered(args.discovered), exclude_quarantine=args.exclude_quarantine
        )
    elif args.command == "pytest-args":
        out = build_pytest_args(
            config, _read_discovered(args.discovered), exclude_quarantine=args.exclude_quarantine
        )
    else:
        out = build_playwright_args(
            config,
            lane=args.lane,
            base_grep=args.base_grep,
            base_grep_invert=args.base_grep_invert,
            exclude_quarantine=args.exclude_quarantine,
        )
    if out:
        print("\n".join(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
