---
name: backend-code-structure
description: Use when creating or moving backend modules, splitting a large module, placing a new test file, or patching a dependency in a test. Polyweb package layering, where each kind of code lives, test-tree placement, and the consumer-site monkeypatch seam.
---

# Backend code structure

Lint, type, complexity, file-length, and import-boundary limits are CI gates (`api-unit`, see `AGENTS.md`). This skill explains the package layering that `scripts/ci/check_layer_boundaries.py` enforces and the conventions no tool checks.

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

- Imports go downward only. `scripts/ci/check_layer_boundaries.py` enforces these rules in `api-unit` (`uv run python scripts/ci/check_layer_boundaries.py`; rule details in `scripts/ci/README.md`):
  - `downward-only`: ranks are transport 3, `services/` 2, `adapters/`/`persistence/`/`infrastructure/` 1, `models/`/`configuration/`/the `polyweb` root 0. No package imports a higher rank.
  - `transport-isolation`: `routers/`, `mcp/`, and `cli/` do not import each other.
  - `pure-models`: `models/` and `polyweb/__init__.py` import only `models/` (never `configuration/`).
  - `vendor-isolation`: `adapters/` and `persistence/` do not import each other; `infrastructure/` does not import `adapters/`. (`infrastructure/` may import `persistence/` and `configuration/`; `adapters/` may import `infrastructure/`.)
  - `package-isolation`: `polyweb` never imports `polyweb_provider_mock`.
  - `unlayered-package`: a new top-level subpackage must get a layer in the script before it can be imported.
- The gate counts every import: module level, function local, under `TYPE_CHECKING`, relative, and literal `import_module("polyweb...")`. A function-local import does not get around it.
- `models/`: Pydantic contracts only (`models/contracts.py`, `models/observability.py`). No transport, DB, or vendor SDK imports. Every new domain contract is a Pydantic model.
- `configuration/`: settings, env loaders, provider registries; cached accessors, no business logic.
- `adapters/`: one per vendor; map vendor HTTP/SDK errors into domain contracts.
- `infrastructure/`: domain-free plumbing (HTTP clients, logging, circuit breakers, keyring).
- `persistence/`: repositories, tables, Alembic revisions; returns domain models.
- When a lower layer needs a name from a higher one, move the name down (a contract to `models/`, a setting or path default to `configuration/`) and keep a re-export in the old module (`from polyweb.models.provider_names import ProviderName as ProviderName`) while callers move.
- Split an oversized module along these responsibilities, not into `_part2.py` files. Keep re-exports in the old module only while callers move.

## Provider mock layering (`polyweb-provider-mock/src/polyweb_provider_mock/`)

The same script checks the mock in the `provider-mock` workflow (`--package polyweb_provider_mock`):

- `package-isolation`: the mock never imports `polyweb`.
- `mock-foundations`: `models`, `settings`, `windows`, `content`, `corpus`, `db`, `access`, and `faults` never import `store`, `pipeline`, `scenarios`, `providers`, `openrouter_jev`, `admin`, `app`, `server`, or `cli`.
- `plugin-isolation`: modules in `providers/` never import `app`, `admin`, `server`, `cli`, `pipeline`, `scenarios`, or `openrouter_jev`, and never another named plugin. Shared code goes in `providers/base.py` or a `providers/_<shared>.py` helper listed in the script (`_exa_firecrawl_common`, `_parallel_account`); `providers/__init__.py` discovers plugins dynamically.
- `unlayered-package`: a new top-level mock module must be added to the script's foundation or upper set.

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
