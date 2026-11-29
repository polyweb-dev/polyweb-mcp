---
name: backend-code-quality
description: Use when you format code, verify type safety, audit before PR submission, or fix lint, type, complexity, file-length or CRAP findings across src/polyweb, polyweb-provider-mock and tests/. Review code quality, audit changes, enforce import hygiene, check cyclomatic complexity (McCabe <= 10), the 1000-line module cap, CRAP scores, dead code, and strict typing with Ruff, MyPy, check_file_length.py and crapper.
---

# Code Quality & Static Analysis with Ruff & MyPy

Automated code quality auditing, import boundary verification, dead-code detection, cyclomatic complexity checks, module size limits, CRAP scores, and strict type safety verification.

The `api-unit` Woodpecker workflow runs every static check in section 1 before the unit tests and writes the full output to `test_reports/lint/` (see `scripts/ci/README.md`). A lint failure does not stop the unit tests or coverage; the step fails at the end. Existing violations are flagged, not exempted: fix them in their own PRs, never by raising a threshold or adding a per-file ignore.

## 1. Execution Path: Choose the Lightest Path

**Audit Pipeline**: `uv run ruff format --check ──> uv run ruff check ──> uv run mypy ──> check_file_length.py ──> pytest (CI: api-unit) ──> CRAP (CI: code-quality-crap)`

The static checks are fast and safe to run locally. Run the test suites and the CRAP workflow in Woodpecker CI, not on the shared host (AGENTS.md, "Cloud test runs").

* **Inner Loop (Active Development / Single File)**:
  ```bash
  uv run ruff format src/polyweb/services/routing.py && uv run ruff check src/polyweb/services/routing.py
  ```
* **Fast Typecheck**:
  ```bash
  uv run mypy
  ```
* **Auto-Fix Safe Lint & Format Issues**:
  ```bash
  uv run ruff check --fix && uv run ruff format
  ```
* **File-Length Check (1000 physical lines per production module)**:
  ```bash
  uv run python scripts/ci/check_file_length.py                     # src/polyweb + polyweb-provider-mock/src
  uv run python scripts/ci/check_file_length.py --json-out test_reports/lint/python-file-lengths.json
  uv run python scripts/ci/check_file_length.py src/polyweb --exclude 'src/polyweb/adapters/*'  # one tree, extra exclude
  ```
  Exit 0 = clean, 1 = at least one file over the limit, 2 = usage error. Alembic revisions (`src/polyweb/persistence/migrations/**`) and test trees are excluded.
* **Outer Loop (Pre-PR / Full Audit)** — same order as the `api-unit` CI step:
  ```bash
  uv run ruff format --check src tests scripts/ci scripts/crap_report.py
  uv run ruff check src tests scripts/ci scripts/crap_report.py
  uv run mypy
  uv run python scripts/ci/check_file_length.py
  (cd polyweb-provider-mock && uv run ruff check . && uv run ruff format --check . && uv run mypy src)
  ```
  Then trigger `api-unit` (and `api-integration` when it applies) for the branch; do not run the full pytest suite on the shared host.
* **CRAP Scores & Advisory Duplication (CI: `code-quality-crap`)**: CRAP = CC² × (1 − coverage)³ + CC. The workflow combines unit + integration coverage, runs `crapper --use-existing-coverage src/polyweb`, writes `test_reports/crap/backend-crap.{txt,json}` with `scripts/crap_report.py --threshold 30 --check`, and writes an advisory structural-duplication report (`test_reports/crap/dry-backend.txt`) via `dryer`. To run locally:
  ```bash
  uv run --no-sync python scripts/ci/backend_coverage.py combine combined .gitea-packages/unit .gitea-packages/integration
  uv run --group crapper crapper --use-existing-coverage src/polyweb
  uv run scripts/crap_report.py --threshold 30 --json-out test_reports/crap/backend-crap.json
  uv run --group dryer dryer --min-lines 10 --min-nodes 40 --threshold 0.85 src/polyweb
  ```

---

## 2. Core Guardrails & Rule Sets

| Rule Set | Code | Threshold / Rule | Scope |
| :--- | :--- | :--- | :--- |
| **Cyclomatic Complexity** | `C901` | McCabe Complexity $\le 10$ (`[tool.ruff.lint.mccabe]`) | `src/` and `polyweb-provider-mock/src` (exempt only in `tests/**` and Alembic `src/polyweb/persistence/migrations/**`) |
| **Module Size** | `check_file_length.py` | $\le 1000$ physical lines (blank lines and comments count) | `src/polyweb`, `polyweb-provider-mock/src` (no migrations, no tests) |
| **CRAP Score** | `crapper` + `scripts/crap_report.py` | CRAP $\le 30$ per function | `src/polyweb` and `polyweb-ui/src` (CI `code-quality-crap`) |
| **Strict Type Safety** | MyPy | `strict = true`, no untyped defs, explicit `T \| None` | Workspace-wide (`polyweb`) |
| **Dead Code / Unused Items** | `F401`, `F841` | 0 unused imports or variables | Workspace-wide |
| **Code Simplification** | `SIM`, `B` | Simplify nested conditionals, avoid bug patterns | Workspace-wide |
| **Modern Python 3.12+** | `UP` | Enforce `X \| Y` unions, built-in generic collections (`list[str]`) | Workspace-wide |
| **Import Hygiene** | `I`, `TID` | Deterministic isort ordering, clean boundaries | Workspace-wide |

---

## 3. Troubleshoot Predictably

| Symptom | Cause | Action |
| :--- | :--- | :--- |
| **`C901 ... is too complex (X > 10)`** | Function has too many branches/loops | Extract nested helper functions or replace `if/elif` chains with dictionary dispatch tables. Do not add a `per-file-ignores` entry. |
| **`check_file_length.py`: `<file>: N lines (limit 1000, …)`** | Module holds more than one responsibility | Split it along package responsibilities (`backend-code-structure` skill); keep re-exports in the old module only while callers move. |
| **CRAP above 30 in `backend-crap.txt`** | Complex function with little test coverage | Add unit tests for its branches first (lowers the coverage term), then reduce complexity. |
| **`RUF023 __slots__ is not sorted`** | `__slots__` tuple elements are out of alphabetical order | Sort tuple items alphabetically: `__slots__ = ("a", "b")`. |
| **`Incompatible return value type`** | Missing explicit `None` handling in union | Use `T \| None` return annotation and guard with `if result is None:` before returning. |
| **`Function is missing a type annotation`** | Untyped parameter or return under strict MyPy | Add explicit type annotations to all parameters and return types (`def f(x: int) -> str:`). |
| **`F401 ... imported but unused`** | Leftover or unreferenced import | Remove unused import or add `# noqa: F401` if required for re-export in `__init__.py`. |
| **`Untyped import error (import-untyped)`** | 3rd-party dependency lacks py.typed marker | Add `# type: ignore[import-untyped]` on the specific import line. |

---

## 4. Checklist

- [ ] `uv run ruff format --check` exits with all files formatted.
- [ ] `uv run ruff check` exits with 0 lint, dead code, or complexity errors.
- [ ] `uv run mypy` exits with 0 type errors across all source files.
- [ ] `uv run python scripts/ci/check_file_length.py` reports no module over 1000 lines (or the PR does not add to an existing violation).
- [ ] The `api-unit` pipeline at the head SHA passes (lint gate, unit tests, coverage); `test_reports/lint/summary.txt` lists no failed checks.
- [ ] For refactors of complex code: `code-quality-crap` shows no new function above CRAP 30.


