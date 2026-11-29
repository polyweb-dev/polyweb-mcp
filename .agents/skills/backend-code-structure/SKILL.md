---
name: backend-code-structure
description: Use when creating or moving backend modules, splitting a large module, placing a new test file, or patching a dependency in a test. Polyweb package layering, where each kind of code lives, test-tree placement, and the consumer-site monkeypatch seam.
---

# Backend code structure

Lint, type, complexity, and file-length limits are CI gates (`api-unit`, see `scripts/ci/README.md`). This skill covers only the conventions no tool checks.

## Package layering (`src/polyweb/`)

```
routers/  mcp/  cli/          transport: thin handlers, no inline DB queries
        │
    services/                 business logic, routing, orchestration
   ┌────┼──────────────┐
adapters/  persistence/  infrastructure/
   └────┴───────┬──────┘
   models/  configuration/    foundations
```

- Imports go downward only. `services/` and `persistence/` never import from `routers/`, `mcp/`, or `cli/`. No tool enforces this.
- `models/`: Pydantic contracts only (`models/contracts.py`, `models/observability.py`). No transport, DB, or vendor SDK imports. Every new domain contract is a Pydantic model.
- `configuration/`: settings, env loaders, provider registries; cached accessors, no business logic.
- `adapters/`: one per vendor; map vendor HTTP/SDK errors into domain contracts.
- `infrastructure/`: domain-free plumbing (HTTP clients, logging, circuit breakers, keyring).
- `persistence/`: repositories, tables, Alembic revisions; returns domain models.
- A real mutual reference (for example control-plane config injected into the MCP server) uses a function-local import, never a module-level one. Prefer moving the shared contract to `models/` first.
- Split an oversized module along these responsibilities, not into `_part2.py` files. Keep re-exports in the old module only while callers move.

## Test placement

- `tests/unit/<package>/test_<module>.py` mirrors `src/polyweb/<package>/<module>.py`. No real SQLite, migrations, or network.
- `tests/integration/<package>/`: real SQLite, Alembic migrations, full FastAPI or MCP lifecycles, CLI against a real DB. If any test in a module touches one of these, the whole module goes here.
- Special integration trees: `adversarial/` (security and leakage), `latency/` (run only by `api-latency`), `scripts/` (repository scripts).
- `tests/unit/bdd/`: pytest tests of the Behave harness itself (`environment.py` hooks and step helpers).

## Patch at the consumer

Patch the name where it is imported and used, not where it is defined. `services/execution.py` does `from polyweb.adapters.registry import adapter_factory`, so:

```python
monkeypatch.setattr("polyweb.services.execution.adapter_factory", fake)   # works
monkeypatch.setattr("polyweb.adapters.registry.adapter_factory", fake)    # no effect: consumer holds its own reference
```

## Paths

Anchor file paths with `Path(__file__).resolve().parents[N]` (N matched to directory depth) or `Path.cwd()` for workspace paths. Do not build paths from chains of `".."`.
