---
name: backend-code-structure
description: Use when creating new modules, refactoring backend code, structuring tests, or auditing package boundaries. Guidelines and conventions for backend module boundaries, package responsibilities, import hygiene, and mirrored unit/integration/BDD test layouts.
---

# Backend Code Structure & Architecture Guidelines

A clean, modular architecture enforcing single responsibility per package, unidirectional dependencies, clean import boundaries, and a mirrored test layout.

---

## 1. Package Responsibilities (`src/<app>/`)

Modules are strictly organized by operational role and dependency layering:

| Package | Purpose & Ownership | Constraints & Rules |
| :--- | :--- | :--- |
| **`models/`** | Domain contracts, DTOs, schemas, enums, validation. | Pure data structures. Use Pydantic explicitly for each contract. Do not import transport, database, or vendor SDK modules. |
| **`configuration/`** | Settings models, environment variable loaders, provider configs, registries. | Exposes cached/singleton accessors. No operational business logic. |
| **`services/`** | Core business logic, routing, monitoring, orchestration, and domain workflows. | Distinct from HTTP routers. Depends on models, persistence, and adapters via interfaces. |
| **`adapters/`** | External third-party integrations implementing unified interfaces. | Encapsulates vendor-specific HTTP/SDK calls and error mapping into domain contracts. |
| **`infrastructure/`** | Cross-cutting technical plumbing (HTTP clients, logging, resilience/circuit breakers, secrets/keyring). | Reusable technical utilities; independent of domain business rules. |
| **`persistence/`** | Storage repositories, database ORM/tables, migration runners, and Alembic version scripts. | Owns schema definitions and raw queries. Returns domain models or entity aggregates. |
| **`routers/`** | Transport-layer endpoints (REST API, control plane). | Thin handlers: validate request parameters, call services, and return responses. No inline DB queries. |
| **`mcp/`** | MCP server composition, surface schemas, tool registrations, and lifecycle execution. | Exposes capabilities via the Model Context Protocol; delegates work to services/adapters. |

The codebase uses Pydantic actively. `models/contracts.py` and `models/observability.py` define the domain contracts as Pydantic models. Each new domain contract must use Pydantic explicitly.

---

## 2. Dependency Flow & Import Hygiene

### Unidirectional Dependency Flow

```
[ routers/ & mcp/ ] (Transport Layer)
        │
        ▼
   [ services/ ] (Domain Logic & Orchestration)
   ┌────┼──────────────┐
   ▼    ▼              ▼
[ adapters/ ]  [ persistence/ ]  [ infrastructure/ ]
   │    │              │                │
   └────┴───────┬──────┴────────────────┘
                ▼
      [ models/ & configuration/ ] (Foundations)
```

1. **Strict Layering**: Upper layers may import from lower layers; lower layers must never import from upper layers. Never import from `routers/` or `mcp/` inside `services/` or `persistence/`.
2. **Package Import Paths**: Use explicit, absolute package imports (e.g., `from polyweb.models.contracts import SearchRequest`). Avoid relative imports spanning across package boundaries (`../../`).
3. **Clean `__init__.py` Markers**: Keep package initializers lean. Avoid eager cascading imports that cause circular dependency chains.
4. **Circular Dependency Handling**:
   - Prefer extracting shared contracts to `models/` or using dependency injection.
   - If runtime composition demands a mutual reference (e.g., control-plane config injection inside an MCP server), keep the import **localized inside the calling function or method**, never at module level.

---

## 3. Test Structure & Classification

Mirror the source tree under `tests/` split strictly by execution speed and runtime boundaries:

```text
tests/
  conftest.py                     # Root shared fixtures, fake adapters, and test configuration
  fixtures/                       # Static mock payloads and JSON fixtures
  unit/                           # Fast, isolated tests with zero live I/O
    adapters/                     # Mirrors src/<app>/adapters/
    configuration/                # Mirrors src/<app>/configuration/
    infrastructure/               # Mirrors src/<app>/infrastructure/
    models/                       # Mirrors src/<app>/models/
    services/                     # Mirrors src/<app>/services/
    persistence/                  # Mirrors src/<app>/persistence/ (no real database)
    routers/                      # Mirrors src/<app>/routers/ (handlers with stubbed services)
    cli/                          # Mirrors src/<app>/cli/
    mcp/                          # Fast MCP surface/schema tests
    bdd/                          # Pytest tests of BDD harness hooks and steps
  integration/                    # Tests touching real SQLite, migrations, or multi-module transport
    routers/                      # FastAPI endpoint workflows with real/in-memory dependencies
    persistence/                  # SQLite storage repositories and Alembic migrations
    services/                     # Services exercising real persistence or OAuth flows
    mcp/                          # Full MCP server runtime lifecycle tests
    cli/                          # CLI entry points against a real database
    adversarial/                  # Security, leakage, and adversarial lifecycle test suites
    latency/                      # Latency gates; run only by the api-latency workflow
    scripts/                      # Repository scripts (for example scripts/seed_dev.py)
  bdd/
    features/
      *.feature                   # Gherkin scenario files
      environment.py              # Scenario lifecycle hooks
      steps/
        *.py                      # Shared step definition modules
```

### Classification Criteria
- **Unit (`tests/unit/`)**: Fast and fully isolated. External SDKs, HTTP calls, and database sessions are mocked/stubbed.
- **Integration (`tests/integration/`)**: Uses a real SQLite database, executes Alembic migrations, or tests complete FastAPI/MCP transport lifecycles. If any test in a module touches real integration boundaries, classify the module under `integration/`.
- **Mirroring Convention**: Name test files after the module they test (`src/polyweb/services/routing.py` $\rightarrow$ `tests/unit/services/test_routing.py`).
- **Characterization Before Refactoring**: Before splitting a large module or refactoring complex orchestration, lock existing behavior with a focused characterization test first, then restructure and prove behavior did not change.

---

## 4. Mocking & Path Seams

- **Mock at the Consumer Lookup Site**: Always patch symbols where they are *imported and used*, not where they are defined.
  - *Correct*: `monkeypatch.setattr("polyweb.services.execution.adapter_factory", fake)` (`services/execution.py` does `from polyweb.adapters.registry import adapter_factory`)
  - *Incorrect*: `monkeypatch.setattr("polyweb.adapters.registry.adapter_factory", fake)` (the consumer keeps its own reference)
- **Stable Path Resolution**: Never calculate file paths using brittle relative levels. Always anchor using `Path(__file__).resolve().parents[N]` matched to directory depth, or use `Path.cwd()` when resolving workspace paths.

---

## 5. Size & Complexity Budgets

These budgets are enforced in CI (`api-unit` lint gate); see the `backend-code-quality` skill for commands.

- **Module size**: at most 1000 physical lines per production module (`scripts/ci/check_file_length.py`). Alembic revisions and tests are exempt. When a module nears the cap, split it along the package responsibilities in section 1, not into `_part2.py` files.
- **Function complexity**: McCabe ≤ 10 (`C901`) in `src/polyweb` and `polyweb-provider-mock/src`. Only `tests/**` and `src/polyweb/persistence/migrations/**` are exempt.
- **CRAP**: functions above 30 in the `code-quality-crap` report are refactor candidates; add tests before you restructure them.

---

## 6. Pre-Commit Verification Checklist

When adding new modules, moving code, or updating package boundaries, run:

- [ ] New source modules placed in the appropriate `src/<app>/<package>/` subpackage.
- [ ] Any new subpackage includes an `__init__.py` file.
- [ ] No circular imports introduced at module scope.
- [ ] Unit tests placed in `tests/unit/<package>/` mirroring source layout.
- [ ] Tests touching DB/migrations or app lifecycles placed in `tests/integration/<package>/`.
- [ ] Mock patches target consumer lookup sites.
- [ ] No module over 1000 lines and no new `C901` finding.
- [ ] Static checks pass locally:
  ```bash
  uv run ruff check src tests
  uv run mypy
  uv run python scripts/ci/check_file_length.py
  ```
- [ ] The `api-unit` and `api-integration` Woodpecker workflows pass at the head SHA (run the suites in CI, not on the shared host).
