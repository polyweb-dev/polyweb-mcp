#!/usr/bin/env python3
"""Fail when a Python module imports across a forbidden package boundary.

Two packages have import policies. `polyweb` (`src/polyweb`) has four layers,
and imports go downward only:

    3 transport     routers, mcp, cli
    2 services      services
    1 data / I/O    adapters, persistence, infrastructure
    0 foundations   models, configuration, and the package root `polyweb`

`polyweb_provider_mock` (`polyweb-provider-mock/src/polyweb_provider_mock`) has
foundation modules (models, settings, windows, content, corpus, db, access, faults)
below store, pipeline, scenarios, providers, openrouter_jev, admin, app, server,
and cli.

Rules (each violation names one):

    package-isolation    polyweb and polyweb_provider_mock never import each other
    downward-only        polyweb: no import of a higher-ranked layer
    transport-isolation  polyweb: routers, mcp, and cli do not import each other
    pure-models          polyweb: models and the package root import only models
    vendor-isolation     polyweb: adapters and persistence do not import each
                         other, and infrastructure does not import adapters
    mock-foundations     mock: foundation modules import no store, pipeline,
                         scenarios, providers, openrouter_jev, admin, app,
                         server, or cli
    plugin-isolation     mock: providers/ imports no app, admin, server, cli,
                         pipeline, scenarios, or openrouter_jev, and no other
                         named plugin (only base, _exa_firecrawl_common,
                         _parallel_account, or the providers package root)
    unlayered-package    every subpackage or top-level module has a layer

Every import counts: module level, function local, under `TYPE_CHECKING`,
relative, and `import_module("...")` with a literal name. The check parses with
`ast` only (no imports are executed), visits files in sorted order, and sorts
the report by path, line, target, then rule. Alembic revisions
(`src/polyweb/persistence/migrations/**`) are skipped. Exclude patterns use
`fnmatch` on repository-relative POSIX paths. Exit status: 0 clean, 1 at least
one violation, 2 usage error. See scripts/ci/README.md.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = "polyweb"
MOCK = "polyweb_provider_mock"

Parts = tuple[str, ...]

#: polyweb subpackage -> (layer, rank). The package root counts as a foundation.
BACKEND_LAYERS: dict[str, tuple[str, int]] = {
    "routers": ("transport", 3),
    "mcp": ("transport", 3),
    "cli": ("transport", 3),
    "services": ("services", 2),
    "adapters": ("data", 1),
    "persistence": ("data", 1),
    "infrastructure": ("data", 1),
    "models": ("foundations", 0),
    "configuration": ("foundations", 0),
    BACKEND: ("foundations", 0),
}
BACKEND_PURE = frozenset({"models", BACKEND})
#: Same-rank polyweb imports that are forbidden: (source, target).
BACKEND_HORIZONTAL_FORBIDDEN = frozenset(
    {("adapters", "persistence"), ("persistence", "adapters"), ("infrastructure", "adapters")}
)

MOCK_FOUNDATIONS = frozenset(
    {"models", "settings", "windows", "content", "corpus", "db", "access", "faults"}
)
MOCK_UPPER = frozenset(
    {
        "store",
        "pipeline",
        "scenarios",
        "providers",
        "openrouter_jev",
        "admin",
        "app",
        "server",
        "cli",
    }
)
MOCK_PLUGIN_FORBIDDEN = frozenset(
    {"app", "admin", "server", "cli", "pipeline", "scenarios", "openrouter_jev"}
)
MOCK_SHARED_PROVIDER_MODULES = frozenset({"base", "_exa_firecrawl_common", "_parallel_account"})

RULES: dict[str, str] = {
    "package-isolation": "polyweb and polyweb_provider_mock never import each other",
    "downward-only": "polyweb: a subpackage imports only its own or a lower-ranked layer",
    "transport-isolation": "polyweb: routers, mcp, and cli do not import each other",
    "pure-models": "polyweb: models and the package root import only models",
    "vendor-isolation": (
        "polyweb: adapters and persistence do not import each other; infrastructure "
        "does not import adapters"
    ),
    "mock-foundations": (
        "polyweb_provider_mock: models, settings, windows, content, corpus, db, access, and "
        "faults import no store, pipeline, scenarios, providers, openrouter_jev, admin, app, "
        "server, or cli"
    ),
    "plugin-isolation": (
        "polyweb_provider_mock: providers/ imports no app, admin, server, cli, "
        "pipeline, scenarios, or openrouter_jev, and no other named plugin (only base, "
        "_exa_firecrawl_common, _parallel_account, or the providers package root)"
    ),
    "unlayered-package": "every subpackage or top-level module is assigned to a layer",
}


def top(parts: Parts) -> str:
    """First level below the package root; the root itself names the package."""

    return parts[1] if len(parts) > 1 else parts[0]


def backend_rule(source: Parts, target: Parts) -> str | None:
    """Rule an import from ``source`` to ``target`` breaks inside polyweb."""

    if target[0] == MOCK:
        return "package-isolation"
    if target[0] != BACKEND:
        return None
    src, dst = top(source), top(target)
    if src == dst:
        return None
    if dst not in BACKEND_LAYERS:
        return "unlayered-package"
    src_layer, src_rank = BACKEND_LAYERS[src]
    dst_layer, dst_rank = BACKEND_LAYERS[dst]
    if src in BACKEND_PURE and dst != "models":
        return "pure-models"
    if dst_rank > src_rank:
        return "downward-only"
    if src_layer == dst_layer == "transport":
        return "transport-isolation"
    if (src, dst) in BACKEND_HORIZONTAL_FORBIDDEN:
        return "vendor-isolation"
    return None


def mock_plugin_rule(source: Parts, target: Parts) -> str | None:
    """Rule a ``providers/`` module breaks by importing ``target``."""

    dst = top(target)
    if dst in MOCK_PLUGIN_FORBIDDEN:
        return "plugin-isolation"
    if dst != "providers" or len(target) < 3:
        return None
    plugin = target[2]
    own = source[2] if len(source) > 2 else None
    if plugin in MOCK_SHARED_PROVIDER_MODULES or plugin == own:
        return None
    return "plugin-isolation"


def mock_rule(source: Parts, target: Parts) -> str | None:
    """Rule an import from ``source`` to ``target`` breaks inside the mock."""

    if target[0] == BACKEND:
        return "package-isolation"
    if target[0] != MOCK:
        return None
    src, dst = top(source), top(target)
    if dst not in MOCK_FOUNDATIONS | MOCK_UPPER | {MOCK}:
        return "unlayered-package"
    if src in MOCK_FOUNDATIONS and dst in MOCK_UPPER:
        return "mock-foundations"
    if src == "providers":
        return mock_plugin_rule(source, target)
    return None


@dataclass(frozen=True)
class Policy:
    package: str
    package_dir: str
    excludes: tuple[str, ...]
    groups: frozenset[str]
    rule_for: Callable[[Parts, Parts], str | None]


POLICIES: dict[str, Policy] = {
    BACKEND: Policy(
        BACKEND,
        "src/polyweb",
        ("src/polyweb/persistence/migrations/**",),
        frozenset(BACKEND_LAYERS),
        backend_rule,
    ),
    MOCK: Policy(
        MOCK,
        "polyweb-provider-mock/src/polyweb_provider_mock",
        (),
        MOCK_FOUNDATIONS | MOCK_UPPER | {MOCK},
        mock_rule,
    ),
}


@dataclass(frozen=True, order=True)
class Violation:
    path: str
    line: int
    target: str
    rule: str
    source: str

    def to_json(self) -> dict[str, object]:
        return {
            "path": self.path,
            "line": self.line,
            "source": self.source,
            "target": self.target,
            "rule": self.rule,
        }


@dataclass(frozen=True)
class Report:
    packages: tuple[Policy, ...]
    excludes: tuple[str, ...]
    files_checked: int
    violations: tuple[Violation, ...]

    def to_json(self) -> dict[str, object]:
        return {
            "packages": [
                {
                    "package": policy.package,
                    "package_dir": policy.package_dir,
                    "excludes": list(policy.excludes),
                }
                for policy in self.packages
            ],
            "excludes": list(self.excludes),
            "rules": dict(RULES),
            "files_checked": self.files_checked,
            "violation_count": len(self.violations),
            "violations": [item.to_json() for item in self.violations],
        }


def relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def is_excluded(rel_path: str, excludes: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(rel_path, pattern) for pattern in excludes)


def module_parts(package: str, file: Path, package_dir: Path) -> Parts:
    """Dotted module path of ``file``; ``__init__`` modules name their package."""

    parts = (package, *file.relative_to(package_dir).with_suffix("").parts)
    return parts[:-1] if parts[-1] == "__init__" else parts


def is_module(package_dir: Path, parts: Parts) -> bool:
    """Whether ``parts`` (below the package root) names a module or subpackage."""

    path = package_dir.joinpath(*parts[1:])
    return path.is_dir() or path.with_suffix(".py").is_file()


def resolve_relative(node: ast.ImportFrom, parts: Parts, is_package: bool) -> str:
    base = list(parts if is_package else parts[:-1])
    if node.level > 1:
        base = base[: max(0, len(base) - (node.level - 1))]
    return ".".join([*base, node.module] if node.module else base)


def literal_import_module(node: ast.Call) -> str | None:
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    if name != "import_module" or not node.args:
        return None
    first = node.args[0]
    if isinstance(first, ast.Constant) and isinstance(first.value, str):
        return first.value
    return None


def from_targets(
    node: ast.ImportFrom, module: str, package: str, package_dir: Path
) -> Iterator[Parts]:
    """Targets of one ``from`` import; ``from pkg import submodule`` names the submodule."""

    base = tuple(module.split("."))
    for alias in node.names:
        candidate = (*base, alias.name)
        if base[0] == package and is_module(package_dir, candidate):
            yield candidate
        else:
            yield base


def imported_modules(
    tree: ast.AST, parts: Parts, is_package: bool, package_dir: Path
) -> Iterator[tuple[int, Parts]]:
    """Yield ``(line, dotted target parts)`` for every import in the tree."""

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, tuple(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom):
            module = resolve_relative(node, parts, is_package) if node.level else node.module
            if module:
                for target in from_targets(node, module, parts[0], package_dir):
                    yield node.lineno, target
        elif isinstance(node, ast.Call):
            literal = literal_import_module(node)
            if literal is not None:
                yield node.lineno, tuple(literal.split("."))


def check_file(policy: Policy, file: Path, package_dir: Path, rel_path: str) -> list[Violation]:
    try:
        tree = ast.parse(file.read_bytes(), filename=rel_path)
    except SyntaxError as exc:
        raise ValueError(f"Cannot parse {rel_path}: {exc.msg} (line {exc.lineno})") from exc
    parts = module_parts(policy.package, file, package_dir)
    source = ".".join(parts)
    if top(parts) not in policy.groups:
        return [Violation(rel_path, 1, "", "unlayered-package", source)]
    is_package = file.name == "__init__.py"
    violations: list[Violation] = []
    for line, target in imported_modules(tree, parts, is_package, package_dir):
        rule = policy.rule_for(parts, target)
        if rule is not None:
            violations.append(Violation(rel_path, line, ".".join(target), rule, source))
    return violations


def check(root: Path, packages: Sequence[str], excludes: Sequence[str]) -> Report:
    resolved_root = root.resolve()
    policies = tuple(POLICIES[name] for name in packages)
    checked = 0
    violations: set[Violation] = set()
    for policy in policies:
        directory = (resolved_root / policy.package_dir).resolve()
        if not directory.is_dir():
            raise ValueError(f"Package folder does not exist: {policy.package_dir}")
        skip = [*policy.excludes, *excludes]
        for file in sorted(item for item in directory.rglob("*.py") if item.is_file()):
            rel_path = relative(file, resolved_root)
            if is_excluded(rel_path, skip):
                continue
            checked += 1
            violations.update(check_file(policy, file, directory, rel_path))
    return Report(policies, tuple(excludes), checked, tuple(sorted(violations)))


def render(report: Report) -> str:
    rows = [
        f"{item.path}:{item.line}: {item.rule}: "
        + (f"{item.source} imports {item.target}" if item.target else f"{item.source} has no layer")
        for item in report.violations
    ]
    files = len({item.path for item in report.violations})
    names = ", ".join(policy.package for policy in report.packages)
    summary = (
        f"{len(report.violations)} layer-boundary violations in {files} of "
        f"{report.files_checked} Python files ({names})"
    )
    return "\n".join([*rows, summary])


def write_json(report: Report, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report.to_json(), indent=2) + "\n", encoding="utf-8")


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", type=Path, default=ROOT, help="repository root for paths")
    parser.add_argument(
        "--package",
        action="append",
        choices=sorted(POLICIES),
        default=[],
        help="package policy to check; may repeat (default: all)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="extra fnmatch pattern on repository-relative paths; may repeat",
    )
    parser.add_argument("--json-out", type=Path, help="write the JSON report to this file")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    packages: Mapping[str, None] = dict.fromkeys(args.package or POLICIES)
    try:
        report = check(args.root, list(packages), args.exclude)
    except ValueError as exc:
        print(f"check_layer_boundaries: {exc}", file=sys.stderr)
        return 2
    if args.json_out is not None:
        write_json(report, args.json_out)
    print(render(report))
    return 1 if report.violations else 0


if __name__ == "__main__":
    sys.exit(main())
