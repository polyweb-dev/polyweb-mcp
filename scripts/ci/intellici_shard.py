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
_MAX_REGEX_BYTES = 65_536
_PYTEST_COMPLEMENT_BYTES = 524_288
_MAX_ARGV_BYTES = 1_048_576
_PW_SEP = "\u203a"
_B64_RE = re.compile(r"^[A-Za-z0-9_-]+=*$")
_REGEX_META_RE = re.compile(r"([.^$*+?{}\[\]\\|()])")
_PW_LOC_RE = re.compile(r":\d+:\d+$")
_PW_PROJ_RE = re.compile(rf"^\[([^\]]+)\]\s*{_PW_SEP}\s*(.+)$")
_PW_TRAIL_TAGS_RE = re.compile(r"(?:\s+@[^\s]+)+$")


class EmptySelectionError(Exception):
    """Raised when an active shard/quarantine filter leaves 0 runnable tests."""


def _log(msg: str) -> None:
    print(f"intellici_shard: {msg}", file=sys.stderr)


def _dedupe(items: Sequence[str]) -> tuple[str, ...]:
    vals = (r.replace("\r", " ").replace("\n", " ").strip() for r in items)
    return tuple(dict.fromkeys(v for v in vals if v))


def _parse_b64(raw: str, env_name: str) -> tuple[str, ...] | None:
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
        return None
    return _dedupe(data)


def decode_b64_list(raw: str, env_name: str) -> tuple[str, ...]:
    """Decode unpadded URL-safe base64 UTF-8 JSON string array; fail-open on bad input."""
    return _parse_b64(raw, env_name) or ()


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
    shard_known_tests: tuple[str, ...] = ()
    quarantine_tests: tuple[str, ...] = ()
    priority_tests: tuple[str, ...] = ()
    serial_tests: tuple[str, ...] = ()
    playwright_workers: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> IntelliCIConfig:
        s = os.environ if env is None else env
        idx, total = _parse_shard_bounds(s)
        raw = s.get("SHARD_TESTS_B64", "").strip()
        st = _parse_b64(raw, "SHARD_TESTS_B64") if raw else _load_list(s, "", "SHARD_TESTS")
        qk = ("INTELLICI_QUARANTINE_TESTS", "QUARANTINE_TESTS")
        return cls(
            idx,
            total,
            st or (),
            () if st is None else _load_list(s, "SHARD_KNOWN_TESTS_B64"),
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


def _shard_partition(
    xs: Sequence[str], own: Sequence[str], k: Sequence[str], cfg: IntelliCIConfig, pw: bool = False
) -> tuple[list[str], bool]:
    """Partition `xs` with 100% union coverage; returns `(chosen, fallback)`."""
    i, n = cfg.shard_index, cfg.shard_total
    st, pfx, n_tot = f"{i}/{n}", "playwright " if pw else "", len(xs)
    if cfg.shard_known_tests:
        skip = set(own) | set(k)
        rem = [x for x in xs if x not in skip and crc32_shard(x, n) == i]
        chosen, fb, mk, ru = [*own, *rem], False, len(own), len(rem)
    elif cfg.shard_tests and (not xs or len(own) == n_tot):
        chosen, fb, mk, ru = list(own), False, len(own), 0
    else:
        if cfg.shard_tests:
            m = f"--shard={st}" if pw else "deterministic CRC32 sharding"
            _log(
                f"{pfx}shard {st}: SHARD_KNOWN_TESTS_B64 absent; "
                f"falling back to {m} to preserve 100% coverage"
            )
        chosen = list(xs) if pw else [x for x in xs if crc32_shard(x, n) == i]
        fb, mk, ru = bool(cfg.shard_tests), 0, len(chosen)
    _log(f"{pfx}shard {st} matched_known={mk} remainder_unknown={ru} total={len(chosen)}/{n_tot}")
    return chosen, fb


def select_tests(
    discovered: Sequence[str], cfg: IntelliCIConfig, *, exclude_quarantine: bool = False
) -> SelectionResult:
    """Apply deterministic sharding, quarantine filtering, and failure-first ordering."""
    items, fb = list(_dedupe(discovered)), False
    if cfg.shard_total <= 1:
        chosen = items
    else:
        own = list(_match_ranks(items, cfg.shard_tests))
        kn = list(_match_ranks(items, cfg.shard_known_tests))
        chosen, fb = _shard_partition(items, own, kn, cfg)
    quarantined = list(_match_ranks(chosen, cfg.quarantine_tests))
    if exclude_quarantine and quarantined:
        q_set = set(quarantined)
        chosen = [n for n in chosen if n not in q_set]
        _log(f"excluded {len(quarantined)} quarantined test(s)")
    if prio := _match_ranks(chosen, cfg.priority_tests):
        chosen = sorted(chosen, key=lambda n: prio.get(n, len(cfg.priority_tests)))
    return SelectionResult(tuple(chosen), tuple(quarantined), fb)


def format_status(cfg: IntelliCIConfig) -> str:
    """Return a single-line summary of active IntelliCI overrides."""
    if cfg == IntelliCIConfig():
        return "IntelliCI overrides: none"
    extra = f" playwright_workers={cfg.playwright_workers}" if cfg.playwright_workers else ""
    return (
        f"IntelliCI overrides: shard={cfg.shard_index}/{cfg.shard_total} "
        f"assigned={len(cfg.shard_tests)} known={len(cfg.shard_known_tests)} "
        f"priority={len(cfg.priority_tests)} quarantine={len(cfg.quarantine_tests)} "
        f"serial={len(cfg.serial_tests)}{extra}"
    )


def _behave_emit(names: Sequence[str], items: Sequence[str], excl: bool) -> list[str]:
    def _rx(xs: Sequence[str], neg: bool) -> str:
        bare = _dedupe([n.rsplit("::", 1)[-1].strip() if "::" in n else n for n in xs])
        alt = "|".join(escape_regex(n) for n in bare)
        return rf"^(?!(?:{alt})\s*$).*$" if neg else rf"^(?:{alt})\s*$"

    if len((expr := _rx(names, excl)).encode("utf-8")) <= _MAX_REGEX_BYTES:
        return ["--name", expr]
    if not excl and items:
        if not (excluded := [n for n in items if n not in set(names)]):
            return []
        if len((alt_e := _rx(excluded, True)).encode("utf-8")) <= _MAX_REGEX_BYTES:
            return ["--name", alt_e]
    _log(f"behave --name regex exceeds {_MAX_REGEX_BYTES} bytes; failing open to full suite")
    return []


def build_behave_args(
    cfg: IntelliCIConfig, discovered: Sequence[str] | None = None, exclude_quarantine: bool = True
) -> list[str]:
    """Build safe Behave `--name` filter args; raises EmptySelectionError on 0 remaining tests."""
    active_q = exclude_quarantine and bool(cfg.quarantine_tests)
    if cfg.shard_total <= 1 and not active_q:
        return []
    if discovered is None and cfg.shard_total > 1 and cfg.shard_tests:
        discovered = cfg.shard_tests
    items: list[str] = []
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
    return _behave_emit(names, items, excl) if names else []


def _pytest_bound(
    safe: Sequence[str], nodeids: Sequence[str], selected: Sequence[str], target: str, prio: bool
) -> list[str]:
    args = ["--", *safe]
    if target and not prio and sum(len(a.encode()) + 1 for a in args) > _PYTEST_COMPLEMENT_BYTES:
        if not (excl := [t for t in _dedupe(nodeids) if t not in set(selected)]):
            return ["--", target]
        if all(not t.startswith("-") for t in excl):
            desel = [*[x for t in excl for x in ("--deselect", t)], "--", target]
            if sum(len(a.encode()) + 1 for a in desel) < sum(len(a.encode()) + 1 for a in args):
                args = desel
    if sum(len(a.encode()) + 1 for a in args) > _MAX_ARGV_BYTES:
        _log(f"pytest argv exceeds {_MAX_ARGV_BYTES} bytes; failing open to full suite")
        return []
    return args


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
    has_prio = bool(_match_ranks(res.selected, cfg.priority_tests))
    if cfg.shard_total <= 1 and not has_prio:
        if not (exclude_q and res.quarantined):
            return []
        if target:
            return [*[x for q in res.quarantined for x in ("--deselect", q)], "--", target]
    safe = [t for t in res.selected if not t.startswith("-")]
    if len(safe) < len(res.selected):
        _log(f"ignored {len(res.selected) - len(safe)} unsafe pytest token(s) starting with '-'")
    return _pytest_bound(safe, nodeids, res.selected, target, has_prio) if safe else []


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
    segs = [s.strip() for s in body.split(_PW_SEP) if s.strip()] or [body]
    segs[-1] = _PW_TRAIL_TAGS_RE.sub("", segs[-1]).strip() or segs[-1]
    return rf"{r'\s+'.join(escape_regex(s) for s in segs)}(?:\s+@|\s*$)"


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
            if _PW_LOC_RE.search(segs[0]):
                segs[0] = _PW_LOC_RE.sub("", segs[0]).rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
            segs[-1] = _PW_TRAIL_TAGS_RE.sub("", segs[-1]).strip() or segs[-1]
            out.append((proj, " ".join(segs)))
    return out


def _pw_compile(pats: Sequence[str]) -> re.Pattern[str] | None:
    return re.compile("|".join(playwright_pattern(n) for n in pats)) if pats else None


def _pw_filter(
    entries: Sequence[tuple[str, str]], proj: str, inc: Sequence[str], exc: Sequence[str]
) -> list[str]:
    titles: list[str] = [t for p, t in entries if p in ("", proj)]
    for pats, keep in ((inc, True), (exc, False)):
        if rx := _pw_compile(pats):
            titles = [t for t in titles if bool(rx.search(t)) is keep]
    return titles


def _pw_emit(bg: str, bi: str, inc: Sequence[str], inv: Sequence[str], sh: str = "") -> list[str]:
    args: list[str] = []
    if inc:
        alt = "|".join(playwright_pattern(n) for n in inc)
        args += ["--grep", f"(?=.*(?:{bg}))(?=.*(?:{alt}))" if bg else f"(?:{alt})"]
    elif bg:
        args += ["--grep", bg]
    if inv_p := ([f"(?:{bi})"] if bi else []) + (
        ["(?:" + "|".join(playwright_pattern(n) for n in inv) + ")"] if inv else []
    ):
        args += ["--grep-invert", "|".join(inv_p)]
    return [*args, f"--shard={sh}", "--pass-with-no-tests"] if sh else args


def _pw_shard(
    cfg: IntelliCIConfig, ents: Sequence[tuple[str, str]], bg: str = ""
) -> tuple[tuple[str, ...], str, bool]:
    if cfg.shard_total <= 1:
        return (), "", False
    native = f"{cfg.shard_index}/{cfg.shard_total}"
    if not ents:
        if cfg.shard_tests and cfg.shard_known_tests:
            return cfg.shard_tests, "", False
        if cfg.shard_tests:
            _log(f"playwright shard {native}: SHARD_KNOWN_TESTS_B64 absent; --shard={native}")
        return (), native, False
    ts = list(_dedupe([t for _, t in ents]))
    o_rx, k_rx = _pw_compile(cfg.shard_tests), _pw_compile(cfg.shard_known_tests)
    owned = [t for t in ts if o_rx and o_rx.search(t)]
    all_k = [t for t in ts if k_rx and k_rx.search(t)]
    chosen, fb = _shard_partition(ts, owned, all_k, cfg, pw=True)
    if fb or (not cfg.shard_known_tests and not cfg.shard_tests):
        return (), native, False
    limit = _MAX_REGEX_BYTES - len(bg.encode()) - 64
    if sum(len(playwright_pattern(t).encode()) + 1 for t in ts) > limit:
        _log(f"playwright shard {native}: regex budget exceeded; falling back to --shard={native}")
        return (), native, False
    return tuple(chosen), "", not chosen


def build_playwright_args(
    cfg: IntelliCIConfig,
    lane: str = "parallel",
    bg: str = "",
    bi: str = "",
    excl_q: bool = True,
    disc: Sequence[str] | None = None,
) -> list[str]:
    """Build safe Playwright args per lane; falls back to `--shard` on empty/oversized selection."""
    if cfg.playwright_workers or cfg.shard_total > 1 or cfg.serial_tests or cfg.quarantine_tests:
        w = cfg.playwright_workers or "default"
        _log(f"playwright lane={lane} workers={w} shard={cfg.shard_index}/{cfg.shard_total}")
    ents = parse_playwright_discovered(disc) if disc is not None else []
    if disc is not None and not ents:
        _log("playwright-args received empty discovered list; failing open")
        return []
    sh_names, native, empty_shard = _pw_shard(cfg, ents, bg)
    q = cfg.quarantine_tests if excl_q else ()
    if lane == "intellici-serial":
        if empty_shard:
            return []
        src = ents or parse_playwright_discovered(cfg.serial_tests)
        pool = _pw_filter(src, "chromium", sh_names, q)
        names = [
            n for n in cfg.serial_tests if any(re.search(playwright_pattern(n), t) for t in pool)
        ]
        out = _pw_emit(bg, bi, names, q, native) if names else []
        return out[:-1] if native and out else out
    inv = list(dict.fromkeys([*q, *(cfg.serial_tests if lane == "parallel" else ())]))
    if not empty_shard and not native and not sh_names and not inv:
        return []
    proj, lane_sh = ("chromium-serial" if lane == "serial" else "chromium"), sh_names
    runnable = [] if empty_shard or native else _pw_filter(ents, proj, sh_names, inv)
    if empty_shard or (ents and not native and not runnable):
        _log(f"playwright lane={lane} has 0 runnable tests after filtering")
        raise EmptySelectionError
    lane_sh = tuple(runnable) if ents and not native and sh_names else lane_sh
    out = _pw_emit(bg, bi, lane_sh, inv, native)
    if any(len(a.encode()) > _MAX_REGEX_BYTES for a in out):
        _log(f"playwright args exceed {_MAX_REGEX_BYTES}B; failing open to unsharded suite")
        fb = _pw_emit(bg, bi, (), inv)
        if all(len(a.encode()) <= _MAX_REGEX_BYTES for a in fb):
            return fb
        return _pw_emit(bg, bi, (), ())
    return out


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
    disc = (
        str(sys.stdin.read()).splitlines()
        if a.discovered == "-"
        else (Path(a.discovered).read_text("utf-8").splitlines() if a.discovered else None)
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
