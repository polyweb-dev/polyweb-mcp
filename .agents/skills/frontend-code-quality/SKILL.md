---
name: frontend-code-quality
description: Use when you are working on frontend and want to verify PR readiness, review code changes, diagnose dependency-cruiser violations, fix ESLint complexity errors, or resolve Knip unused export and dependency reports. Audit architecture boundaries, circular imports, dead code, unused exports, cyclomatic complexity (<= 10), file size (<= 500 lines), nesting depth, and TypeScript type safety in polyweb-ui/src and polyweb-landing/src.
---

# Code Quality & Static Analysis

Enforces architectural boundaries, dead-code elimination, cyclomatic complexity limits, file size limits, and TypeScript type safety across `polyweb-ui/src` (and the same complexity and size budgets in `polyweb-landing/src`).

Every ESLint quality rule is an `error`, not a warning: `pnpm lint` exits non-zero on any finding, including the recommended `react-hooks` rules. The `ui-quality` Woodpecker workflow runs all checks below, writes their output to `test_reports/lint/` (`ui-eslint.txt`, `ui-knip.txt`, ...), still runs `test:coverage` and `build` after a failed check, and fails at the end. Existing violations are flagged, not exempted: fix them, never raise a budget or add an `eslint-disable`.

## 1. Audit Pipeline

**Workflow**: `pnpm depcruise` ──> `pnpm knip` ──> `pnpm lint` ──> `pnpm typecheck`

Run each command from `polyweb-ui/`:

```bash
pnpm depcruise
pnpm knip
pnpm lint
pnpm typecheck
pnpm typecheck:e2e        # Playwright-BDD steps under tests/
pnpm typecheck:bombadil   # Bombadil specs under bombadil/ (ESLint ignores this folder)
```

For `polyweb-landing/`, run `pnpm lint` there; it has the same `complexity` and `max-lines` budgets.

---

## 2. Tools & Rule Matrix

| Tool | Focus Area | Inner-Loop / Targeted Check | Full Command | Config File |
| :--- | :--- | :--- | :--- | :--- |
| **Dependency Cruiser** | Circular imports & resolvable paths | `pnpm depcruise` | `pnpm depcruise` | `.dependency-cruiser.cjs` |
| **Knip** | Dead code, unused exports/deps | `pnpm knip` | `pnpm knip` | `knip.json` |
| **ESLint** | Complexity (≤10), file size (≤500), nesting, style — all `error` | `pnpm exec eslint <target-file>` | `pnpm lint` | `eslint.config.js` |
| **TypeScript** | Strict compile-time type verification | `pnpm exec tsc --noEmit -p tsconfig.vitest.json` | `pnpm typecheck` | `tsconfig.vitest.json` |
| **CRAP** | Complexity × missing coverage per function | — | CI `code-quality-crap` (`test_reports/crap/ui-crap.{txt,json}`) | `scripts/crap_report.py` |
| **Dryer** | Structural duplication candidates (advisory) | `uv run --group dryer dryer --min-lines 10 --min-nodes 40 --threshold 0.85 polyweb-ui/src/<dir>` | CI `code-quality-crap` (`test_reports/crap/dry-ui.txt`) | `pyproject.toml` (`dryer` group) |

---

## 3. Core Boundary Rules & Budgets

`.dependency-cruiser.cjs` declares three rules:

* **`no-circular`**: Zero circular dependencies allowed. A circular dependency causes runtime init faults and broken HMR.
* **`not-to-unresolvable`**: Every import must resolve. This rule catches broken paths and absent packages.
* **`no-orphans`**: This rule warns on each file that no other file imports.
* **Complexity Budget** (`eslint.config.js`, all `error`):
  * `complexity`: max 10 per function.
  * `max-lines`: max 500 physical lines per file (`skipBlankLines: false`, `skipComments: false`, so it matches `wc -l`).
  * `max-depth` 4, `max-nested-callbacks` 3, `max-params` 4, `max-lines-per-function` 100.
  * `react/no-multi-comp`, `react-refresh/only-export-components`, `@typescript-eslint/no-explicit-any`, `@typescript-eslint/no-unused-vars`, and every `react-hooks` recommended rule.
  * Test files (`*.test.*`, `*.spec.*`, `tests/**`, `*.steps.ts`) and the shared fixtures in `src/test/**` are exempt from the size and complexity budgets. `bombadil/**` is not linted; `pnpm typecheck:bombadil` and the `ui-bombadil` workflow check it.

---

## 4. Troubleshoot Predictably

| Symptom | Cause | Action |
| :--- | :--- | :--- |
| **`not-to-unresolvable` error** | An import path is broken or a package is absent | Correct the import path or install the package. |
| **`no-circular` error** | Two files import each other's types/values | Extract shared types or utility functions into a dedicated sub-module. |
| **Knip flags generated files** | Test or coverage output detected as unreferenced files | Keep the generated specs in `tests/features-gen/` outside the `project` globs in `knip.json`. |
| **ESLint `complexity` error (>10)** | Deep branching with multiple `if/else`, `switch`, `?.`, `??`, or `&&/\|\|` | Replace compound conditionals with lookup tables, discriminated-union helpers, or helper extraction. |
| **ESLint `max-lines` error (>500)** | One file holds several components or concerns | Split by `ui/`, `model/`, `api/` (`frontend-code-structure` skill). |
| **`react-hooks/exhaustive-deps` error** | A hook reads a value that is not in its dependency array | Add the dependency, or move the value into the hook; do not disable the rule. |

---

## 5. Review Checklist

- [ ] `pnpm depcruise` exits 0 (`✔ no dependency violations found`).
- [ ] `pnpm knip` exits 0 (0 unused files, exports, or deps).
- [ ] `pnpm lint` exits 0 (0 errors; the config has no warnings left).
- [ ] `pnpm typecheck` and `pnpm typecheck:e2e` exit 0.
- [ ] The `ui-quality` pipeline at the head SHA passes; `test_reports/lint/ui-summary.txt` lists no failed checks.
- [ ] Behavior changes in the browser: run the `verify-polyweb` skill and, for UI invariants, the `ui-bombadil` workflow.
