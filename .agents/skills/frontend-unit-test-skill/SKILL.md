---
name: "frontend-unit-test-skill"
description: "Use when you write or debug Vitest and React Testing Library tests in polyweb-ui/src. Polyweb-specific run flags and the shared fixtures, fetch stubs and render harnesses in src/test/."
---

# Polyweb Vitest Quirks

`AGENTS.md` ("UI unit tests") has the file placement rules and the checks to run. This skill lists only what is specific to this repository.

## Running one file

Run from `polyweb-ui/`. A direct Vitest call needs `--configLoader native`, as the `pnpm test*` scripts do:

```bash
pnpm exec vitest run --configLoader native src/domains/providers/model/providerIdentity.test.ts
```

Run the full suite and coverage (`pnpm test:coverage`) in the `ui-quality` workflow, not on the shared host.

## Environment

- Every test under `src/` runs in `jsdom` with Vitest globals on. The `@` alias points to `src/`.
- `src/test/setup.ts` runs before each test. It clears the access token and `localStorage`, so do not clear them in each test.
- `src/test/resource-metrics.ts` records CPU and heap use per test when `POLYWEB_TEST_METRICS=1`. `POLYWEB_JUNIT_DIR` adds a JUnit report. CI sets both.

## Shared helpers in `src/test/`

Use these helpers before you write a new stub:

| File | Use it for |
| :--- | :--- |
| `fetchMock.ts` | `installFetchStub(handler)`, `installAuthStub(config)`, and the `ok()` / `err()` response builders. |
| `workspaceHarness.tsx` | `installWorkspaceStub`, `renderInProject`, and `leakedAnywhere(secret)` to check that a secret does not show in the DOM. |
| `renderAuthenticated.tsx` | Render with a signed-in auth context. |
| `renderPlayground.tsx`, `projectPlayground.ts` | The Playground harness and project-provider responses. |
| `authFixtures.ts`, `accessFixtures.ts`, `settingsFixtures.ts`, `backendFixtures.ts` | Fixed account IDs, tokens, permission sets, project IDs and settings payloads. |
| `browserStubs.ts` | Fake Web Locks and `BroadcastChannel` for cross-tab session code. |

## Patterns

- Query by role and accessible name (`getByRole("button", { name: /save/i })`, `getByLabelText`), not by CSS structure.
- To mock a streamed response, return an async iterable, not an array:

  ```typescript
  const mockStream = vi.fn().mockImplementation(async function* () {
    yield { delta: "token 1", done: false }
    yield { delta: "token 2", done: true }
  })
  ```
