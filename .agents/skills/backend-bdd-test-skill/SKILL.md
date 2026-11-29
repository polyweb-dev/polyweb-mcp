---
name: backend-bdd-test-skill
description: Use when adding or changing Behave scenarios or step definitions under tests/bdd/features, editing environment.py hooks, or diagnosing Behave failures. Polyweb's Behave harness quirks - per-scenario event loop, tag-driven setup, teardown registration, step typing, and Gherkin table/outline pitfalls.
---

# Backend BDD (Behave)

When to write BDD is in `AGENTS.md`; running `api-bdd` / `api-latency` / `provider-mock` on CI is in `.agents/skills/woodpecker-ci`. Step modules are under `ruff`/`mypy` like other tests. This skill covers the Behave harness quirks.

## Layout

`[tool.behave] paths = ["tests/bdd/features"]`: features and `environment.py` sit there, steps in `tests/bdd/features/steps/`. Live-only features are in `features/live/`. Tests of the harness itself go in `tests/unit/bdd/`.

## Commands & tags

```bash
uv run --no-sync behave tests/bdd/features/quota.feature --tags="not @live and not @latency"
uv run --no-sync behave --dry-run tests/bdd/features/quota.feature   # prints snippets for undefined steps
uv run --no-sync behave --no-capture ...                              # show print/log output
```

- Passing `--tags` **replaces** `pyproject.toml`'s default `not @live`, so always keep `not @live` in offline expressions (`--tags="not @live and not @latency"`). Run `@latency` only when the request path changes or at the latency gate.
- **Live suite (spends API credits — run sparingly locally; CI has no provider secrets)**:
  `POLYWEB_RUN_LIVE=1 uv run --no-sync --env-file .env behave --tags="@live"`.
  The harness reads keys from the process env only. Tinyfish reads `POLYWEB_TINYFISH_API_KEY` (legacy `TINYFISH_API_KEY` also accepted; blank counts as absent). Keyless Keenable scenarios run without a key; keyed ones need `POLYWEB_KEENABLE_API_KEY`.
- **Against the provider mock (`dev-live`)**: `scripts/linux/stack.sh dev live [behave args]` (or manually export `polyweb-mock export-keys`, `POLYWEB_PROVIDER_MOCK_URL`, `POLYWEB_TEST_PROVIDER_MOCK=1`, `POLYWEB_RUN_LIVE=1` and run `--tags="@live and not @latency"`).

## `environment.py` lifecycle

- `before_scenario` decides setup from **tags**. Offline tags (`@monitoring`, `@control`, `@fanout`, `@limits`, `@users`, `@latency`, non-live `@quota`/`@tinyfish`) get only an event loop. Live provider scenarios check for the harness key **before** they create the loop or the HTTP client, and skip with a reason if the key is absent. A skipped scenario allocates nothing. A new provider tag needs a `_has_<x>_tag` helper, a missing-key branch in `_missing_live_key_reason`, and an `_adapter_for` branch.
- Each scenario gets a fresh `context.loop` (`asyncio.new_event_loop()`). Steps are sync: call async code with `context.loop.run_until_complete(...)`. Do not use `asyncio.run()`: it creates and closes its own loop, so clients bound to `context.loop` break (`Event loop is closed`, or `attached to a different loop`).
- `after_scenario` closes resources **by attribute name**. When you attach a new async client or adapter to `context`, add its name to `resource_names` (or the `client` tuple for sync `TestClient`s). Otherwise it leaks across scenarios and Windows cannot delete the temp DB. Register MCP sessions in `context._bdd_mcp_sessions`, OAuth cases in `context._bdd_oauth_cases`, cleanup callables in `context.enc_cleanups`, and a monkeypatch-style patcher as `context._execution_patcher` (undone after the clients close).
- Each scenario uses its own temp-file SQLite DB (`context.database_path`), never `polyweb.db`. Teardown closes every DB user before it unlinks the file.
- Mark a skip with `scenario.skip(reason)` inside `before_scenario`, before any resource is built.

## Step definitions

```python
from typing import Any
from behave import given, when, then  # type: ignore[import-untyped]

@when('I submit a search request for "{query}" with limit {limit:d}')
def step_submit_search(context: Any, query: str, limit: int) -> None:
    context.response = context.loop.run_until_complete(context.engine.search(query=query, limit=limit))
```

- `behave` has no type stubs: keep the `# type: ignore[import-untyped]` on the import, type `context` as `Any`, and annotate the parsed arguments.
- Patterns use `parse`: `{n:d}` int, `{x:f}` float, `{w:w}` one word, `{s}` any text. A bare `{x}` stays a `str`, so convert it yourself (for example `Decimal(x)`).
- The step registry is **global across all step modules**, and `@given`/`@when`/`@then` share one namespace per text. Two modules with the same or overlapping pattern raise `AmbiguousStep` at load time and every feature fails. Search `steps/` before you add a generic phrase.
- An unquoted `{s}` can match more text than you expect, so one pattern can shadow a longer step. Put quotes around string parameters: `"{name}"`.

## Gherkin pitfalls

- `context.table` rows are dicts of **strings**: `row["priority"]` is `"1"`. Convert types and booleans (`row["enabled"] == "true"`) yourself. The step text that owns a table ends with `:`, and the decorator pattern must include that colon.
- `Scenario Outline` substitutes `<placeholder>` text before matching. Write the quotes in the step (`"<provider>"`) so the step pattern stays `"{provider}"`. `{}` needs at least one character, so an empty cell matches no step.
- Each `Examples` row is a separate scenario with its own `before_scenario`/`after_scenario`, so a new loop and DB. Outline rows do not share state.
- Tags on `Examples:` blocks apply only to those rows. Feature-level tags apply to every scenario, which is how `before_scenario` sees provider tags.
