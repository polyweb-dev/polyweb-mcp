---
name: frontend-code-structure
description: Use when you create UI components, place new frontend code, refactor React state, or review imports in polyweb-ui/src. Layer boundaries (app, features, domains, shared), which of them Dependency Cruiser enforces, and React state rules that no linter checks.
---

# Frontend Code Structure (`polyweb-ui/src`)

`pnpm depcruise` (`polyweb-ui/.dependency-cruiser.cjs`) fails CI on the layer rules in the next section. ESLint checks the size and complexity budgets. Check the remaining rules (marked *review only* below) and the React state rules yourself during code review.

## Rules Dependency Cruiser enforces

All are `severity: 'error'`. `tsPreCompilationDeps` is on, so `import type` counts too.

| Rule | Forbids |
| :--- | :--- |
| `shared-stays-independent` | `src/shared/` importing `src/domains/`, `src/features/`, `src/app/` or `src/services/` (tests included) |
| `domains-stay-below-workflows` | `src/domains/` importing `src/features/` or `src/app/` |
| `features-stay-below-app` | `src/features/` importing `src/app/` (tests included) |
| `no-sibling-feature-imports` | `src/features/<a>/` importing `src/features/<b>/` for any other feature `<b>` (tests included) |
| `features-public-entry-only` | Production code outside a feature importing anything in it except `src/features/<name>/index.ts`; unit tests (`*.test.*`, `*.spec.*`) may reach internals |
| `no-prod-to-test` | Production code under `src/` importing `src/test/` |
| `no-circular` | Any import cycle |
| `not-to-unresolvable` | Imports that do not resolve |

`no-orphans` warns on files nothing imports.

## Layers

```text
src/
  app/        # Bootstrap, route gates, shell, provider composition
    layout/     # Sidebar and its parts
    selectors/  # Composition selectors that join several domains
  domains/    # Business models, data ownership, domain APIs; each has index.ts
              # Splits into api/, model/, and where needed state/ and ui/
  features/   # User-facing screens and workflows; splits into ui/ and model/
  shared/     # Business-agnostic primitives: ui/, api/, notifications/, clipboard/, lib/
  test/       # Shared unit-test fixtures and render harnesses
tests/        # Playwright-BDD features, steps and snapshots
bombadil/     # Bombadil property specs
```

Put new code in the layer that matches it. Add a domain or feature folder only for a new business area.

| Layer | May import | Must never import |
| :--- | :--- | :--- |
| `app/` | Feature public APIs (`index.ts`), `domains/`, `shared/` | Private files inside a feature |
| `features/` | Domain public APIs (`index.ts`), `shared/` | Other `features/`, `app/` |
| `domains/` | `shared/` | `features/`, `app/`; other `domains/` (*review only*) |
| `shared/ui` | Other `shared/` primitives | Business models, domain types, API clients |
| `shared/api` | Generic types, `shared/lib` | Domain entities, provider catalogs |

- Imports go one way: `app → features → domains → shared`.
- If feature A must open a dialog or view from feature B, compose them in `app/` with `children` or a render-prop slot, or coordinate through a domain. Examples: `features/playground/model/traceDetailsSlot.ts` and `features/providers/model/addCapacitySlot.ts` declare the slot type; `app/ProjectWorkspace.tsx` fills it; `src/test/` harnesses fill it the same way for tests.
- When two features need the same model helper or presentational piece, move it down into its owning domain (`domains/<name>/{model,ui}/`) and export it from that domain's `index.ts`.
- Every feature exposes the screens and slot types that `app/` uses through `features/<name>/index.ts`. Files inside a feature use relative imports, never their own barrel.
- Route constants a feature needs (for example `LOGIN_PATH`) live in `shared/lib/routes.ts`. Route-table logic stays in `app/routes.ts`; pass it to a feature as a prop (as `App.tsx` passes `returnDestination` to `LoginPage`).
- To join data from two domains, write an `app/selectors/` function or pass the values as typed arguments. Avoid new domain-to-domain imports; existing ones are not yet enforced (*review only*).
- Import another module only through its `index.ts`. Never import your own module through its own barrel, because that causes cyclic initialization (`no-circular` catches it).
- Production code never imports from `src/test/` (enforced) or `tests/`.
- Inside a feature or domain: `ui/` holds presentational components, `model/` holds controller hooks, stores and pure helpers, and `api/` holds endpoint wrappers, wire DTOs and decoders.

## React state

1. Split context by domain (`ProviderContext`, `RoutingContext`, `DashboardContext`). Do not make one large context.
2. Keep transient state local: form drafts, tab selection, row expansion and modal visibility stay in the component or in a feature controller hook such as `usePlaygroundController.ts`.
3. Derive view data during render. Do not copy upstream state into local state with `useEffect`.
4. When a view changes layout (for example, the hero search bar that docks into the header), keep the same DOM node and its focus. Do not unmount it and mount a replacement.

## Typing that the compiler does not catch

- `noUncheckedIndexedAccess` is off, so guard each index lookup: `const item = list[i]; if (!item) return;`.
- Model mutually exclusive states (async status, OAuth pairing phases) as discriminated unions, not as several booleans.
- Do not use `as SomeType` on data that you have not checked. Prefer `satisfies`.
