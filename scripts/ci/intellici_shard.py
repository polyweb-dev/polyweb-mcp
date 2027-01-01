#!/usr/bin/env python3
"""IntelliCI M2 sharding, quarantine, serial-lane & fail-fast helper (stdlib; exit 3 = empty)."""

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

EXIT_EMPTY_SELECTION = 3
_PW_SEP = "\u203a"
_B64_RE = re.compile(r"^[A-Za-z0-9_-]+=*$")
_REGEX_META_RE = re.compile(r"([.^$*+?{}\[\]\\|()])")
_PW_LOC_RE = re.compile(r":\d+:\d+$")
_PW_PROJ_RE = re.compile(rf"^\[([^\]]+)\]\s*{_PW_SEP}\s*(.+)$")


class EmptySelectionError(Exception):
    """Raised when an active shard/quarantine filter leaves 0 runnable tests."""


def _log(msg: str) -> None:
    print(f"intellici_shard: {msg}", file=sys.stderr)


def _dedupe(items: Sequence[str]) -> tuple[str, ...]:
    vals = (r.replace("\r", " ").replace("\n", " ").strip() for r in items)
    return tuple(dict.fromkeys(v for v in vals if v))


def decode_b64_list(raw: str, env_name: str) -> tuple[str, ...]:
    """Decode unpadded URL-safe base64 UTF-8 JSON string array; fail-open on bad input."""
    if not (text := raw.strip()):
        return ()
    try:
        if not _B64_RE.fullmatch(text):
            raise ValueError("invalid base64url")
        padded = text + "=" * (-len(text) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if not isinstance(data, list) or any(not isinstance(x, str) for x in data):
            raise ValueError("non-string-list")
    except (ValueError, binascii.Error, UnicodeDecodeError):
        _log(f"ignoring malformed payload in {env_name}")
        return ()
    return _dedupe(data)


def _load_list(env: Mapping[str, str], b64_key: str, *csv_keys: str) -> tuple[str, ...]:
    if raw_b64 := env.get(b64_key, "").strip():
        return decode_b64_list(raw_b64, b64_key)
    return next((_dedupe(r.split(",")) for k in csv_keys if (r := env.get(k, "").strip())), ())


def _parse_shard_bounds(env: Mapping[str, str]) -> tuple[int, int]:
    rt, ri = env.get("SHARD_TOTAL", "").strip(), env.get("SHARD_INDEX", "").strip()
    if not rt:
        if ri not in ("", "1"):
            _log(f"SHARD_INDEX={ri!r} ignored without SHARD_TOTAL")
        return 1, 1
    total = int(rt) if rt.isascii() and rt.isdigit() and int(rt) >= 1 else None
    if total == 1 and ri in ("", "1"):
        return 1, 1
    if total and total > 1 and ri.isascii() and ri.isdigit() and 1 <= int(ri) <= total:
        return int(ri), total
    _log(f"ignoring invalid SHARD_TOTAL={rt!r} / SHARD_INDEX={ri!r}")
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
        s = os.environ if env is None else env
        idx, total = _parse_shard_bounds(s)
        qk = ("INTELLICI_QUARANTINE_TESTS", "QUARANTINE_TESTS")
        return cls(
            idx,
            total,
            _load_list(s, "SHARD_TESTS_B64", "SHARD_TESTS"),
            _load_list(s, "INTELLICI_QUARANTINE_TESTS_B64", *qk),
            _load_list(s, "INTELLICI_PRIORITY_TESTS_B64"),
            _load_list(s, "INTELLICI_SERIAL_TESTS_B64"),
            s.get("PLAYWRIGHT_WORKERS", "").strip(),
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


def _match_ranks(items: Sequence[str], targets: Sequence[str]) -> dict[str, int]:
    """Match discovered items against exact nodeids, JUnit `classname::name`, or bare leaves."""
    if not targets or not items:
        return {}
    exact, leaf, suffix = {}, {}, {}
    for i, t in enumerate(targets):
        exact.setdefault(t, i)
        if "::" in t:
            suffix.setdefault(t.rsplit("::", 1)[-1].strip(), i)
        elif "/" not in t.split("[", 1)[0]:
            leaf.setdefault(t, i)
    ranks: dict[str, int] = {}
    for n in items:
        if n in exact:
            r: int | None = exact[n]
        elif "::" in n:
            parts = n.split("::")
            mod = parts[0].removesuffix(".py").replace("/", ".")
            jid = f"{'.'.join([mod, *parts[1:-1]])}::{parts[-1]}"
            r = exact.get(jid, leaf.get(parts[-1]))
        else:
            r = suffix.get(n)
        if r is not None:
            ranks[n] = r
    return ranks


def select_tests(
    discovered: Sequence[str], cfg: IntelliCIConfig, *, exclude_quarantine: bool = False
) -> SelectionResult:
    """Apply deterministic sharding, quarantine filtering, and failure-first ordering."""
    items, fallback = list(_dedupe(discovered)), False
    if cfg.shard_total <= 1:
        chosen = items
    elif not cfg.shard_tests:
        chosen = [n for n in items if crc32_shard(n, cfg.shard_total) == cfg.shard_index]
    else:
        matched = list(_match_ranks(items, cfg.shard_tests))
        st = f"{cfg.shard_index}/{cfg.shard_total}"
        _log(f"shard {st} matched {len(matched)}/{len(cfg.shard_tests)} of {len(items)}")
        if matched or not items:
            chosen = matched
        else:
            _log(f"shard {st}: 0 matched; CRC32 fallback")
            chosen = [n for n in items if crc32_shard(n, cfg.shard_total) == cfg.shard_index]
            fallback = True
    quarantined = list(_match_ranks(chosen, cfg.quarantine_tests))
    if exclude_quarantine and quarantined:
        q_set = set(quarantined)
        chosen = [n for n in chosen if n not in q_set]
        _log(f"excluded {len(quarantined)} quarantined test(s)")
    if prio := _match_ranks(chosen, cfg.priority_tests):
        chosen = sorted(chosen, key=lambda n: prio.get(n, len(cfg.priority_tests)))
    return SelectionResult(tuple(chosen), tuple(quarantined), fallback)


def format_status(cfg: IntelliCIConfig) -> str:
    """Return a single-line summary of active IntelliCI overrides."""
    items = (cfg.shard_tests, cfg.quarantine_tests, cfg.priority_tests, cfg.serial_tests)
    if cfg.shard_total <= 1 and not any(items) and not cfg.playwright_workers:
        return "IntelliCI overrides: none"
    extra = f" playwright_workers={cfg.playwright_workers}" if cfg.playwright_workers else ""
    return (
        f"IntelliCI overrides: shard={cfg.shard_index}/{cfg.shard_total} "
        f"assigned={len(cfg.shard_tests)} priority={len(cfg.priority_tests)} "
        f"quarantine={len(cfg.quarantine_tests)} serial={len(cfg.serial_tests)}{extra}"
    )


def build_behave_args(
    cfg: IntelliCIConfig, discovered: Sequence[str] | None = None, exclude_quarantine: bool = True
) -> list[str]:
    """Build safe Behave `--name` filter args; raises EmptySelectionError on 0 remaining tests."""
    active_q = exclude_quarantine and bool(cfg.quarantine_tests)
    if cfg.shard_total <= 1 and not active_q:
        return []
    if discovered is None and cfg.shard_total > 1 and cfg.shard_tests:
        discovered = cfg.shard_tests
    if discovered is None:
        if cfg.shard_total > 1:
            _log("behave-args needs --discovered for hash sharding without SHARD_TESTS_B64")
        names, excl = (cfg.quarantine_tests, True) if active_q else ((), True)
    else:
        if not (items := list(_dedupe(discovered))):
            _log("behave-args received empty discovered list; failing open")
            return []
        res = select_tests(items, cfg, exclude_quarantine=exclude_quarantine)
        if not res.selected:
            raise EmptySelectionError
        names, excl = (res.selected, False) if cfg.shard_total > 1 else (res.quarantined, True)
    if not names:
        return []
    bare = _dedupe([n.rsplit("::", 1)[-1].strip() if "::" in n else n for n in names])
    alt = "|".join(escape_regex(n) for n in bare)
    return ["--name", rf"^(?!(?:{alt})\s*$).*$" if excl else rf"^(?:{alt})\s*$"]


def _pytest_discovered(
    cfg: IntelliCIConfig, disc: Sequence[str], *, exclude_q: bool, target: str
) -> list[str]:
    cleaned = [ln.strip() for ln in disc if ln.strip()]
    nodeids = [ln for ln in cleaned if "::" in ln and not ln.startswith(("=", "-"))] or cleaned
    if not nodeids:
        _log("pytest-args received empty discovered list; failing open")
        return []
    res = select_tests(nodeids, cfg, exclude_quarantine=exclude_q)
    _log(f"pytest selected {len(res.selected)}/{len(nodeids)} (q={len(res.quarantined)})")
    if not res.selected:
        raise EmptySelectionError
    if cfg.shard_total <= 1 and not _match_ranks(res.selected, cfg.priority_tests):
        if not (exclude_q and res.quarantined):
            return []
        if target:
            return [*[x for q in res.quarantined for x in ("--deselect", q)], "--", target]
    safe = [t for t in res.selected if not t.startswith("-")]
    if len(safe) < len(res.selected):
        _log(f"ignored {len(res.selected) - len(safe)} unsafe pytest token(s) starting with '-'")
    return ["--", *safe] if safe else []


def build_pytest_args(
    cfg: IntelliCIConfig, disc: Sequence[str] | None = None, excl_q: bool = True, target: str = ""
) -> list[str]:
    """Build safe pytest args; raises EmptySelectionError on 0 remaining runnable tests."""
    active_q = excl_q and bool(cfg.quarantine_tests)
    if cfg.shard_total <= 1 and not cfg.priority_tests and not active_q:
        return []
    if disc is None and cfg.shard_total > 1 and cfg.shard_tests:
        disc = cfg.shard_tests
    if disc is not None:
        return _pytest_discovered(cfg, disc, exclude_q=excl_q, target=target)
    if not active_q:
        return []
    safe_q = [t for t in cfg.quarantine_tests if "::" in t and not t.startswith("-")]
    if len(safe_q) < len(cfg.quarantine_tests):
        _log("skipping non-nodeid/unsafe direct pytest quarantine token(s); pass --discovered")
    return [tok for t in safe_q for tok in ("--deselect", t)]


def playwright_pattern(name: str) -> str:
    """Normalize Playwright JUnit `classname::Suite > Test` to a JS/Python-safe grep regex."""
    left, sep, right = name.partition("::")
    body = right.strip() if sep and " " not in left and right.strip() else name
    segs = [s.strip() for s in body.split(_PW_SEP) if s.strip()]
    return r"\s+".join(escape_regex(s) for s in segs) if segs else escape_regex(body)


def parse_playwright_discovered(lines: Sequence[str]) -> list[tuple[str, str]]:
    """Parse `playwright test --list` lines into `(project, space_joined_title)` pairs."""
    out: list[tuple[str, str]] = []
    for raw in lines:
        ln = raw.strip()
        if not ln or ln.startswith(("Listing tests:", "Total:", "No tests found")):
            continue
        m = _PW_PROJ_RE.match(ln)
        proj, body = (m.group(1).strip(), m.group(2)) if m else ("", ln)
        if segs := [s.strip() for s in body.split(_PW_SEP) if s.strip()]:
            segs[0] = _PW_LOC_RE.sub("", segs[0])
            out.append((proj, " ".join(segs)))
    return out


def _pw_filter(
    entries: Sequence[tuple[str, str]], proj: str, inc: Sequence[str], exc: Sequence[str]
) -> list[str]:
    titles: list[str] = [t for p, t in entries if p in ("", proj)]
    for pats, keep in ((inc, True), (exc, False)):
        if pats:
            rx = re.compile("|".join(playwright_pattern(n) for n in pats))
            titles = [t for t in titles if bool(rx.search(t)) is keep]
    return titles


def _pw_emit(bg: str, bi: str, inc: Sequence[str], inv: Sequence[str], sh: str = "") -> list[str]:
    args: list[str] = []
    if inc:
        alt = "|".join(playwright_pattern(n) for n in inc)
        args += ["--grep", f"(?=.*(?:{bg}))(?=.*(?:{alt}))" if bg else f"(?:{alt})"]
    elif bg:
        args += ["--grep", bg]
    inv_p = [f"(?:{bi})"] if bi else []
    if inv:
        inv_p.append("(?:" + "|".join(playwright_pattern(n) for n in inv) + ")")
    if inv_p:
        args += ["--grep-invert", "|".join(inv_p)]
    return [*args, f"--shard={sh}", "--pass-with-no-tests"] if sh else args


def _pw_shard(cfg: IntelliCIConfig, ents: Sequence[tuple[str, str]]) -> tuple[tuple[str, ...], str]:
    if cfg.shard_total <= 1:
        return (), ""
    native = f"{cfg.shard_index}/{cfg.shard_total}"
    if not cfg.shard_tests or not ents:
        return (cfg.shard_tests, "") if cfg.shard_tests else ((), native)
    ts = [t for _, t in ents]
    hit = tuple(n for n in cfg.shard_tests if any(re.search(playwright_pattern(n), t) for t in ts))
    _log(f"playwright shard {native} matched {len(hit)}/{len(cfg.shard_tests)} of {len(ts)}")
    if hit:
        return hit, ""
    _log(f"playwright shard {native}: 0 matched; falling back to --shard={native}")
    return (), native


def build_playwright_args(
    cfg: IntelliCIConfig,
    lane: str = "parallel",
    bg: str = "",
    bi: str = "",
    excl_q: bool = True,
    disc: Sequence[str] | None = None,
) -> list[str]:
    """Build safe Playwright args per lane; falls back to `--shard` on empty LPT intersection."""
    if cfg.playwright_workers or cfg.shard_total > 1 or cfg.serial_tests or cfg.quarantine_tests:
        w = cfg.playwright_workers or "default"
        _log(f"playwright lane={lane} workers={w} shard={cfg.shard_index}/{cfg.shard_total}")
    ents = parse_playwright_discovered(disc) if disc is not None else []
    if disc is not None and not ents:
        _log("playwright-args received empty discovered list; failing open")
        return []
    sh_names, native = _pw_shard(cfg, ents)
    q = cfg.quarantine_tests if excl_q else ()
    if lane == "intellici-serial":
        src = ents or parse_playwright_discovered(cfg.serial_tests)
        pool = _pw_filter(src, "chromium", sh_names, q)
        names = [
            n for n in cfg.serial_tests if any(re.search(playwright_pattern(n), t) for t in pool)
        ]
        out = _pw_emit(bg, bi, names, q, native) if names else []
        return out[:-1] if native and out else out
    inv = list(dict.fromkeys([*q, *(cfg.serial_tests if lane == "parallel" else ())]))
    if not native and not sh_names and not inv:
        return []
    proj = "chromium-serial" if lane == "serial" else "chromium"
    if ents and not native and not _pw_filter(ents, proj, sh_names, inv):
        _log(f"playwright lane={lane} has 0 runnable tests after filtering")
        raise EmptySelectionError
    return _pw_emit(bg, bi, sh_names, inv, native)


def _cli_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("status")
    sel = sub.add_parser("select")
    sel.add_argument("--discovered", required=True)
    for flag in ("--exclude-quarantine", "--only-quarantine"):
        sel.add_argument(flag, action="store_true")
    for name in ("behave-args", "pytest-args", "playwright-args"):
        c = sub.add_parser(name)
        c.add_argument("--discovered")
        c.add_argument("--exclude-quarantine", action=argparse.BooleanOptionalAction, default=True)
        if name == "pytest-args":
            c.add_argument("--target", default="")
        elif name == "playwright-args":
            c.add_argument(
                "--lane", choices=("parallel", "serial", "intellici-serial"), default="parallel"
            )
            for opt in ("--base-grep", "--base-grep-invert"):
                c.add_argument(opt, default="")
    return p


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    a, cfg = _cli_parser().parse_args(argv), IntelliCIConfig.from_env(env)
    if a.command == "status":
        print(format_status(cfg))
        return 0
    src = a.discovered
    disc = (
        str(sys.stdin.read()).splitlines()
        if src == "-"
        else (Path(src).read_text("utf-8").splitlines() if src else None)
    )
    try:
        if a.command == "select":
            res = select_tests(disc or [], cfg, exclude_quarantine=a.exclude_quarantine)
            out = list(res.quarantined if a.only_quarantine else res.selected)
        elif a.command == "behave-args":
            out = build_behave_args(cfg, disc, a.exclude_quarantine)
        elif a.command == "pytest-args":
            out = build_pytest_args(cfg, disc, a.exclude_quarantine, a.target)
        else:
            out = build_playwright_args(
                cfg, a.lane, a.base_grep, a.base_grep_invert, a.exclude_quarantine, disc
            )
    except EmptySelectionError:
        return EXIT_EMPTY_SELECTION
    if out:
        print("\n".join(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
