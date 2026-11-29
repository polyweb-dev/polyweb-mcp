---
name: frontend-code-structure
description: Use when you create UI components, place new frontend code, refactor React state, or review imports in polyweb-ui/src. Layer boundaries (app, features, domains, shared) and React state rules that no linter checks.
---

# Frontend Code Structure (`polyweb-ui/src`)

No tool checks the rules in this skill. Dependency Cruiser checks only cycles, unresolved imports and orphans. ESLint checks the size and complexity budgets. Check these rules yourself during code review.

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
| `app/` | `features/`, `domains/`, `shared/` | Private helpers inside a feature |
| `features/` | Domain public APIs (`index.ts`), `shared/` | Other `features/` |
| `domains/` | `shared/` | `features/`, `app/`, other `domains/` |
| `shared/ui` | Other `shared/` primitives | Business models, domain types, API clients |
| `shared/api` | Generic types, `shared/lib` | Domain entities, provider catalogs |

- Imports go one way: `app → features → domains → shared`.
- If feature A must open a dialog or view from feature B, compose them in `app/` with `children` or render props, or coordinate through a domain.
- To join data from two domains, write an `app/selectors/` function or pass the values as typed arguments. Do not import one domain from another.
- Import another module only through its `index.ts`. Never import your own module through its own barrel, because that causes cyclic initialization.
- Production code never imports from `src/test/` or `tests/`.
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
