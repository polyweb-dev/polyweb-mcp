#!/usr/bin/env python3
"""Static AST & manifest drift gate for Polyweb's TLA+ formal models (stdlib only)."""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_REL, RUNNER_REL = Path("formal/tla/manifest.json"), Path("formal/tla/run-tlc.sh")
WORKFLOW_REL, SOURCE_REL = Path(".woodpecker/formal-tla.yaml"), Path("src/polyweb")
EXCLUDED_PREFIX = "src/polyweb/persistence/migrations/"
VALID_STATUSES: frozenset[str] = frozenset({"modeled", "tracked_gap", "exempt"})
_ARRAY_RE = re.compile(r"^(MODELS|EXTRA_MUTANTS)=\((.*?)\)", re.MULTILINE | re.DOTALL)
_QUOTED_RE = re.compile(r'"([^"]+)"')
_CLOCK_LEASE_RE = re.compile(
    r"\b(?:timedelta|expires_at|_clock|monotonic|lease|cooldown|ttl|deadline)\b", re.IGNORECASE
)


@dataclass(frozen=True, order=True)
class Violation:
    rule: str
    path: str
    detail: str


@dataclass(frozen=True)
class DriftReport:
    models_checked: int
    sinks_checked: int
    files_scanned: int
    tracked_gap_count: int
    violations: tuple[Violation, ...]
    diff_advisory: dict[str, Any] | None = None

    def to_json(self) -> dict[str, object]:
        out: dict[str, object] = {**asdict(self), "violation_count": len(self.violations)}
        if self.diff_advisory is None:
            out.pop("diff_advisory", None)
        return out


def load_manifest(root: Path = ROOT, rel: Path = MANIFEST_REL) -> dict[str, Any]:
    path = root / rel
    if not path.is_file():
        raise FileNotFoundError(f"Missing formal manifest: {path}")
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    models = raw.get("models") if isinstance(raw, dict) else None
    sinks = raw.get("governed_sinks", {}) if isinstance(raw, dict) else None
    if not isinstance(models, dict) or not isinstance(sinks, dict):
        raise ValueError(f"Invalid formal manifest structure: {path}")
    if any(not isinstance(v, dict) for v in (*models.values(), *sinks.values())):
        raise ValueError(f"Manifest entries must be objects: {path}")
    return raw


def _models_by_path(manifest: Mapping[str, Any]) -> dict[str, set[str]]:
    by_path: dict[str, set[str]] = {}
    for m, sp in manifest["models"].items():
        for p in sp.get("covered_symbols", {}):
            by_path.setdefault(str(p), set()).add(str(m))
    for s in manifest.get("governed_sinks", {}).values():
        for e in s.get("callers", ()):
            if isinstance(e, Mapping) and e.get("status") in {"modeled", "tracked_gap"}:
                by_path.setdefault(str(e["path"]), set()).add(str(e["model"]))
    return by_path


def watched_paths_from_manifest(manifest: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(_models_by_path(manifest))


def _extract_symbols(tree: ast.Module) -> set[str]:
    fns = (ast.FunctionDef, ast.AsyncFunctionDef)
    return {n.name for n in tree.body if isinstance(n, (*fns, ast.ClassDef))} | {
        f"{n.name}.{m.name}"
        for n in tree.body
        if isinstance(n, ast.ClassDef)
        for m in n.body
        if isinstance(m, fns)
    }


def _scan_sink_calls(
    tree: ast.Module, rel: str, sinks: frozenset[str]
) -> set[tuple[str, str, str]]:
    found, scopes = (
        set[tuple[str, str, str]](),
        (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
    )

    def visit(node: ast.AST, stack: list[str]) -> None:
        if isinstance(node, scopes):
            stack.append(node.name)
            for ch in ast.iter_child_nodes(node):
                visit(ch, stack)
            stack.pop()
            return
        if isinstance(node, ast.Call):
            fn = node.func
            nm = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
            if isinstance(nm, str) and nm in sinks:
                found.add((nm, rel, ".".join(stack) if stack else "<module>"))
        for ch in ast.iter_child_nodes(node):
            visit(ch, stack)

    visit(tree, [])
    return found


def _check_runner_parity(
    root: Path, runner_rel: Path, exp_m: set[str], exp_mut: set[str]
) -> list[Violation]:
    runner, rel = root / runner_rel, runner_rel.as_posix()
    if not runner.is_file():
        return [Violation("runner-parity", rel, "missing run-tlc.sh")]
    arr: dict[str, set[str]] = {"MODELS": set(), "EXTRA_MUTANTS": set()}
    for m in _ARRAY_RE.finditer(runner.read_text(encoding="utf-8")):
        body = "\n".join(ln.split("#", 1)[0] for ln in m.group(2).splitlines())
        arr[m.group(1)] = {
            Path(v).as_posix().removesuffix(".tla") for v in _QUOTED_RE.findall(body)
        }
    rm, rmut = arr["MODELS"], {f"{m}Mutant" for m in arr["MODELS"]} | arr["EXTRA_MUTANTS"]
    return [
        *(Violation("runner-parity", rel, f"not in manifest: {m}") for m in sorted(rm - exp_m)),
        *(Violation("runner-parity", rel, f"not in run-tlc.sh: {m}") for m in sorted(exp_m - rm)),
        *(Violation("runner-parity", rel, f"mutant mismatch: {m}") for m in sorted(rmut ^ exp_mut)),
    ]


def _check_models_and_runner(
    root: Path, models: Mapping[str, Any], runner_rel: Path
) -> list[Violation]:
    viols, tla_root = list[Violation](), runner_rel.parent
    exp_m, exp_mut, exp_tla = set[str](), set[str](), set[str]()
    for name, spec in sorted(models.items()):
        for field in ("spec", "cfg", "statechart"):
            rel = str(spec.get(field, ""))
            if not rel or not (root / rel).is_file():
                viols.append(Violation("manifest-file", rel or name, f"missing {field}"))
        sp = Path(str(spec.get("spec", tla_root / f"{name}.tla")))
        rsp = sp.relative_to(tla_root) if sp.is_relative_to(tla_root) else Path(name)
        exp_tla.add(sp.as_posix())
        exp_m.add(rsp.as_posix().removesuffix(".tla"))
        for mut in spec.get("mutants", ()):
            exp_mut.add((rsp.parent / str(mut)).as_posix())
            exp_tla.add((sp.parent / f"{mut}.tla").as_posix())
            for ext in (".tla", ".cfg"):
                mrel = (sp.parent / f"{mut}{ext}").as_posix()
                if not (root / mrel).is_file():
                    viols.append(Violation("manifest-file", mrel, f"missing mutant {ext}"))
    tla_dir = root / tla_root
    disk = (
        {p.relative_to(root).as_posix() for p in tla_dir.rglob("*.tla")}
        if tla_dir.is_dir()
        else set()
    )
    for p in sorted(disk - exp_tla) if tla_dir.is_dir() else ():
        viols.append(Violation("unregistered-spec", p, "unregistered .tla"))
    return viols + _check_runner_parity(root, runner_rel, exp_m, exp_mut)


def _check_covered_symbols(
    root: Path, models: Mapping[str, Any], parsed: dict[str, ast.Module]
) -> list[Violation]:
    viols, cache = list[Violation](), dict[str, set[str]]()
    for model, spec in sorted(models.items()):
        for rel, syms in sorted(spec.get("covered_symbols", {}).items()):
            fp = root / rel
            if not fp.is_file():
                viols.append(Violation("missing-file", rel, f"covered by {model}"))
                continue
            tree = parsed.setdefault(rel, ast.parse(fp.read_text(encoding="utf-8"), filename=rel))
            defined = cache.setdefault(rel, _extract_symbols(tree))
            for s in syms:
                if s not in defined:
                    viols.append(Violation("missing-symbol", rel, f"{model} missing `{s}`"))
    return viols


def _validate_caller(sink: str, e: Any, sink_models: frozenset[str]) -> Violation | None:
    if not isinstance(e, Mapping):
        return Violation("invalid-caller-entry", sink, f"non-object caller in `{sink}`")
    p, c, st = str(e.get("path", "")), str(e.get("caller", "")), str(e.get("status", ""))
    if not p or not c or st not in VALID_STATUSES:
        return Violation("invalid-caller-entry", p or sink, f"invalid entry for `{sink}`")
    if st in {"modeled", "tracked_gap"} and str(e.get("model", "")) not in sink_models:
        return Violation("invalid-caller-entry", p, f"{sink}::{c} model not in sink models")
    if st in {"tracked_gap", "exempt"} and not str(e.get("reason", "")).strip():
        return Violation("invalid-caller-entry", p, f"{sink}::{c} missing `reason`")
    return None


def _register_sinks(
    sinks: Mapping[str, Any], all_models: frozenset[str]
) -> tuple[list[Violation], set[tuple[str, str, str]], int]:
    viols, reg, gaps = list[Violation](), set[tuple[str, str, str]](), 0
    for sink, info in sorted(sinks.items()):
        raw_m = info.get("models")
        if not isinstance(raw_m, list) or not raw_m or any(str(m) not in all_models for m in raw_m):
            viols.append(Violation("invalid-sink-entry", sink, f"invalid models for `{sink}`"))
            continue
        sm = frozenset(str(m) for m in raw_m)
        for e in info.get("callers", ()):
            if (err := _validate_caller(sink, e, sm)) is not None:
                viols.append(err)
            elif (key := (sink, str(e["path"]), str(e["caller"]))) in reg:
                viols.append(Violation("invalid-caller-entry", key[1], f"dup `{sink}::{key[2]}`"))
            else:
                reg.add(key)
                gaps += int(e["status"] == "tracked_gap")
    return viols, reg, gaps


def _check_governed_sinks(
    root: Path, manifest: Mapping[str, Any], parsed: dict[str, ast.Module]
) -> tuple[list[Violation], int, int]:
    sinks: Mapping[str, Any] = manifest.get("governed_sinks", {})
    viols, reg, gaps = _register_sinks(sinks, frozenset(manifest["models"]))
    disc: set[tuple[str, str, str]] = set()
    scanned, src, s_names = 0, root / SOURCE_REL, frozenset(sinks)
    for fp in sorted(src.rglob("*.py")) if src.is_dir() else ():
        rel = fp.relative_to(root).as_posix()
        if not rel.startswith(EXCLUDED_PREFIX):
            scanned += 1
            tree = parsed.setdefault(rel, ast.parse(fp.read_text(encoding="utf-8"), filename=rel))
            disc.update(_scan_sink_calls(tree, rel, s_names))
    for s, r, c in sorted(disc - reg):
        viols.append(Violation("unregistered-writer", r, f"`{c}` -> `{s}`"))
    for s, r, c in sorted(reg - disc):
        viols.append(Violation("stale-writer", r, f"`{c}` !-> `{s}`"))
    return viols, scanned, gaps


def _check_workflow_triggers(root: Path, watched: Iterable[str], wf_rel: Path) -> list[Violation]:
    wf = root / wf_rel
    if not wf.is_file():
        return [Violation("ci-trigger-drift", wf_rel.as_posix(), "missing workflow file")]
    m = re.search(r"include:\n((?:[ \t]*- [^\n]*\n?)+)", wf.read_text(encoding="utf-8"))
    pats = [ln.strip()[2:].strip().strip("\"'") for ln in (m.group(1).splitlines() if m else ())]
    return [
        Violation("ci-trigger-drift", wf_rel.as_posix(), f"unwatched `{p}`")
        for p in sorted(watched)
        if not any(fnmatch.fnmatchcase(p, pat) for pat in pats if pat)
    ]


def _git_lines(root: Path, args: Sequence[str]) -> list[str]:
    proc = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or f"git {args[0]} failed ({proc.returncode})")
    return proc.stdout.splitlines()


def _build_diff_advisory(
    root: Path, manifest: Mapping[str, Any], base: str, head: str
) -> dict[str, Any]:
    raw_chg = _git_lines(root, ["diff", "--name-only", f"{base}...{head}"])
    chg, by_path = [s for ln in raw_chg if (s := ln.strip())], _models_by_path(manifest)
    w_chg = sorted(p for p in chg if p in by_path)
    aff = sorted({m for p in w_chg for m in by_path[p]})
    hits, cur = list[str](), ""
    for ln in _git_lines(root, ["diff", "-U0", f"{base}...{head}", "--", *w_chg]) if w_chg else ():
        if ln.startswith("+++ b/"):
            cur = ln[6:]
        elif ln.startswith("+") and not ln.startswith("+++") and _CLOCK_LEASE_RE.search(ln[1:]):
            hits.append(f"{cur}: {ln[1:].strip()[:100]}")
    gaps = [
        f"{s} :: {e['path']}::{e['caller']} ({e['model']})"
        for s, info in sorted(manifest.get("governed_sinks", {}).items())
        for e in info.get("callers", ())
        if isinstance(e, Mapping) and e.get("status") == "tracked_gap" and e.get("model") in aff
    ]
    aff_files: set[str] = set()
    for m in aff:
        sp = manifest["models"].get(m, {})
        d = Path(str(sp.get("spec", "formal/tla/x.tla"))).parent
        aff_files.update(str(sp[k]) for k in ("spec", "cfg") if sp.get(k))
        for mut in sp.get("mutants", ()):
            aff_files.update({(d / f"{mut}.tla").as_posix(), (d / f"{mut}.cfg").as_posix()})
    return {
        "changed_watched_files": w_chg,
        "affected_models": aff,
        "formal_touched": any(p in aff_files for p in chg),
        "clock_lease_hits": hits[:20],
        "tracked_gaps": gaps,
    }


def _format_markdown(r: DriftReport) -> str:
    hdr = f"- Models: **{r.models_checked}** | Sinks: **{r.sinks_checked}**"
    lines = [
        "### Formal TLA+ Drift Gate",
        f"{hdr} | Files: **{r.files_scanned}** | Gaps: **{r.tracked_gap_count}**"
        f" | Violations: **{len(r.violations)}**",
        *(f"  - `{v.rule}` `{v.path}`: {v.detail}" for v in r.violations[:30]),
    ]
    if (adv := r.diff_advisory) and adv["changed_watched_files"]:
        st = "synced" if adv["formal_touched"] else "advisory (`formal/tla/` unchanged)"
        mods = ", ".join(f"`{m}`" for m in adv["affected_models"])
        lines.append(f"- Affected models ({st}): {mods}")
        for title, items in (
            ("Clock/lease primitives touched", adv["clock_lease_hits"]),
            ("Tracked unmodeled writers on affected models", adv["tracked_gaps"]),
        ):
            if items:
                lines += [f"- **{title}:**", *(f"  - `{x}`" for x in items[:10])]
    return "\n".join(lines) + "\n"


def check(
    root: Path = ROOT,
    *,
    manifest_rel: Path = MANIFEST_REL,
    runner_rel: Path = RUNNER_REL,
    workflow_rel: Path = WORKFLOW_REL,
    base: str | None = None,
    head: str = "HEAD",
    strict_sync: bool = False,
) -> DriftReport:
    m = load_manifest(root, manifest_rel)
    models, parsed = m["models"], dict[str, ast.Module]()
    viols = _check_models_and_runner(root, models, runner_rel) + _check_covered_symbols(
        root, models, parsed
    )
    sv, scanned, gaps = _check_governed_sinks(root, m, parsed)
    viols += sv + _check_workflow_triggers(root, watched_paths_from_manifest(m), workflow_rel)
    adv = _build_diff_advisory(root, m, base, head) if base else None
    if strict_sync and adv and adv["changed_watched_files"] and not adv["formal_touched"]:
        aff, chg_s = ", ".join(adv["affected_models"]), ", ".join(adv["changed_watched_files"])
        viols.append(Violation("sync-missing", chg_s, f"no formal/tla/ ({aff})"))
    return DriftReport(
        len(models), len(m.get("governed_sinks", {})), scanned, gaps, tuple(sorted(viols)), adv
    )


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=ROOT)
    p.add_argument("--manifest", type=Path, default=MANIFEST_REL)
    p.add_argument("--base")
    p.add_argument("--head", default="HEAD")
    p.add_argument("--strict-sync", action="store_true")
    p.add_argument("--json-out", type=Path)
    p.add_argument("--markdown-summary-out", type=Path)
    a = p.parse_args(argv)
    try:
        r = check(
            a.root, manifest_rel=a.manifest, base=a.base, head=a.head, strict_sync=a.strict_sync
        )
    except (FileNotFoundError, ValueError, RuntimeError, SyntaxError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for out_p, txt, mode in (
        (a.json_out, json.dumps(r.to_json(), indent=2) + "\n", "w"),
        (a.markdown_summary_out, _format_markdown(r), "a"),
    ):
        if out_p is not None:
            out_p.parent.mkdir(parents=True, exist_ok=True)
            with out_p.open(mode, encoding="utf-8") as fh:
                fh.write(txt)
    if r.violations:
        print("\n".join(f"{v.rule}: {v.path}: {v.detail}" for v in r.violations))
        return 1
    print(f"Formal drift OK: {r.models_checked} models, {r.sinks_checked} sinks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
