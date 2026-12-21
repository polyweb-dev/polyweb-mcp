---
name: verify-polyweb
description: "Drive the real Polyweb dashboard (React UI on VITE_PORT, API on POLYWEB_API_PORT, provider mock on POLYWEB_PROVIDER_MOCK_PORT) the way a user does and capture proof: screenshots, ARIA snapshots, HTTP/console telemetry, and DOM invariants. Use it to verify a UI or API change end to end, to reproduce a dashboard bug, or before you claim that a Polyweb feature works."
---

# Verify Polyweb

Polyweb's primary surface is the dashboard in `polyweb-ui/` (Vite dev server), backed by the FastAPI app (`src/polyweb/routers/`) and, in the `dev` stack, by the provider mock (`polyweb-provider-mock/`), which answers for every search provider with fake keys. This skill launches that stack, checks that it is safe to drive, drives it through `control-polyweb` (Playwright + Chromium from `polyweb-ui/node_modules`, no extra installs), and keeps the evidence.

The feature map in [`features/README.md`](features/README.md) is the maintained recipe book. Read it before you drive a feature.

Set the helper once per shell (all commands below assume it):

```bash
alias control-polyweb="$PWD/.agents/skills/verify-polyweb/scripts/control-polyweb.mjs"   # run from the repo root
```

## Launch

Use the `dev` stack only. It sends every provider call to the mock with fake keys, uses the disposable `polyweb.mock-dev.db` on its own Docker volume, and seeds the fixtures. Never verify against `npd` (real providers, real credits) or `pd` (production).

1. Ports come from the worktree root `.env`: `POLYWEB_API_PORT`, `POLYWEB_MCP_PORT`, `VITE_PORT`, `POLYWEB_PROVIDER_MOCK_PORT` (main checkout: 8201, 8200, 5174, 8202; `polyweb_wt_N`: 82N1, 82N0, 5174+N, 82N2). `control-polyweb` reads the same file.
2. Start the backend and the mock. This builds the images, starts the mock, seeds the mock and the Polyweb DB once, then starts `api` and `mcp` and waits for health checks:

   ```bash
   scripts/linux/stack.sh dev up
   ```

   Ready when it prints `[OK] API http://127.0.0.1:<POLYWEB_API_PORT>  MCP ...` and `Mock http://127.0.0.1:<POLYWEB_PROVIDER_MOCK_PORT>/_mock/health  Log in as admin1@example.com.`
3. Start the UI dev server (the stack never runs it). Vite proxies `/api`, `/auth`, `/users`, `/search`, `/fetch`, `/dashboard`, `/stats` to `POLYWEB_API_PORT`:

   ```bash
   (cd polyweb-ui && exec pnpm dev) > /tmp/polyweb-verify-vite.log 2>&1 &
   echo $! > /tmp/polyweb-verify-vite.pid
   ```

   Ready when the log shows `Local:   http://localhost:<VITE_PORT>/`. Vite binds `localhost`, which can resolve to IPv6 `[::1]` only, so use `http://localhost:<VITE_PORT>`, not `127.0.0.1`.
   A Vite server that is already running is acceptable only if `control-polyweb doctor` reports `ui-owned-by-this-checkout ok` and `ui-proxies-to-api ok`. Never stop a Vite process you did not start.
4. Run `control-polyweb doctor` and require `doctor: healthy`.

From an empty data dir: `scripts/linux/stack.sh dev down -v`, then `scripts/linux/stack.sh dev up`. `down -v` deletes the mock state and the mock-dev DB volume. The next `up` migrates the DB and reseeds it. After `stack.sh dev cli reset` or `cli seed --reset`, the mock keys change, so `down -v` and `up` again.

Seeded fixtures (`scripts/seed_dev.py`, password `PolywebDev123!` unless `POLYWEB_DEV_PASSWORD` overrides it):

| Account | Role | Projects |
| --- | --- | --- |
| `admin1@example.com` (`--auth admin`) | system admin, owns every vault key | admin of Alpha and Gamma |
| `admin2@example.com` | system admin | admin of Alpha, Beta, Gamma |
| `user1@example.com` (`--auth member`) | no system permissions | member of Alpha and Beta with STANDARD bits (search, fetch, traces, usage) |
| `user2@example.com`, `user3@example.com` | none | members of Alpha/Beta, Beta |

Projects: `Alpha - Shared team` (slug `alpha`, one keyed pool per mock provider, keys labelled `dev-<provider>`), `Beta - Single admin` (`beta`, keyless Keenable and Tavily pools `dev-<provider>-keyless`), `Gamma - Admins only` (`gamma`, no pools). Their ids are UUIDs, so recipes use the `{alpha}`, `{beta}`, `{gamma}` placeholders. `control-polyweb` reads them from the signed-in user's Projects table.

Cache warmup: `scripts/linux/stack.sh dev up` passes `--seed-cache` to `scripts/seed_dev.py` (using the seeded `PolywebDev123!` account against the provider mock, never live providers) so `Alpha` starts with deterministic cache hits, misses, bypasses, and stored entries across S1–S5.

Teardown is in **Cleanup**.

## Doctor

```bash
control-polyweb doctor            # human table; exit 3 if any check fails
control-polyweb doctor --json     # machine-readable
control-polyweb doctor --no-login # skip the credential check (it creates one session row)
```

The doctor only reads: it sends GET probes, plus one form login unless you pass `--no-login`. It checks that:

- `api-health`: `GET <api>/health` returns `{"status":"ok"}`. `api-build` reports the `openapi.json` title and version.
- `provider-mock`: `GET <mock>/_mock/health` returns `status: ok` and `seeded: true`. `mock-faults`: no fault scenario is left applied by an earlier run.
- `stack-owns-api-port` and `stack-owns-mock-port`: `docker ps` shows this worktree's Compose project (`polyweb-mcp-dev`, `polyweb-wtN-dev`) bound to `127.0.0.1:<POLYWEB_API_PORT>->8001` (healthy) and `127.0.0.1:<POLYWEB_PROVIDER_MOCK_PORT>->8212`. A host-run `uv run polyweb-api` on the same port fails this check.
- `ui-dev-server` and `ui-is-vite-dev`: `<ui>/` serves the SPA shell (`id="root"`) and `/@vite/client` answers.
- `ui-proxies-to-api`: `<ui>/users/me` returns the API's `401` JSON. A `502` means that Vite runs but the API is down or Vite proxies to another port.
- `ui-owned-by-this-checkout`: the process that listens on `VITE_PORT` has its cwd in this checkout's `polyweb-ui` and no `VITE_BACKEND_URL` override.
- `seeded-login`: `POST /auth/jwt/login` accepts `admin1@example.com` under the dashboard's browser contract: `Origin: <ui origin>` plus `X-Polyweb-Client: browser`. Node's `fetch` always sends `Sec-Fetch-Mode`, which the API treats as browser evidence (`src/polyweb/infrastructure/browser_auth.py`), so a bare form post gets `403 browser request rejected`. A 403 here means the UI origin is missing from `POLYWEB_AUTH_BROWSER_ORIGINS`.
- `playwright`: `@playwright/test` resolves from `polyweb-ui` and its Chromium is installed.
- `driver-lock` and `auth-state`: no other `control-polyweb` drives this UI now. Also shows which cached sessions exist.

Run the doctor before the first drive, after any failed drive, and whenever something looks wrong. A failed check means you fix the stack and do not drive.

## Drive

Each `control-polyweb` invocation starts one headless Chromium and signs in through the real **Sign in** form. Logins are throttled by the API (`src/polyweb/persistence/login_throttle.py`: 5 attempts per account+peer and 20 per peer per 15 minutes, failed or not, and every host process shares one Docker peer), so rely on the cached sessions, avoid ad hoc `curl` logins, and never kill a driver mid-run: the refresh cookie rotates, and an unsaved rotation forces a fresh login. It reuses the cached session if one is still valid. Before it acts, it reads the user's project ids from `/projects`. After every step it waits for a semantic settle (API requests that started before the main frame committed a new document are dropped at its `domcontentloaded`, because Chromium never reports the old document's requests finished): no requests in flight for 400 ms and no visible `Loading…`, `Restoring your session`, `Wait while the keys load`, `Executing...` or `aria-busy="true"` markers, within 8000 ms. Then it runs the telemetry and DOM invariants below.

```bash
control-polyweb visit '/p/{alpha}/activity' --auth admin --viewport 1440x900
control-polyweb run '[{"goto":"/p/{alpha}/playground"},{"fill":{"role":"textbox","name":"Search query","value":"polyweb"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}}},{"expect":{"role":"region","name":"Returned results"},"timeout":20000},{"capture":"results"}]'
control-polyweb run steps.json --auth member --keep-going
control-polyweb journey                                   # all 6 sections at 1440x900 and 1024x768
control-polyweb journey --keep-going                      # run every step even after a product failure, so one bug cannot hide the rest of a section
control-polyweb journey --only playground,activity --viewports 1440x900
control-polyweb projects --auth member                    # {"alpha": "<uuid>", "beta": "<uuid>", ...}
```

Flags: `--auth admin|member|none` (default `admin`), `--viewport WxH`, `--viewports A,B` (journey), `--out DIR`, `--keep-going` (run, journey), `--no-faults` (journey skips the mock outage), `--video` (visit, run: also record `<out>/video-<role>.webm`), `--timeout-ms N` (default wait for sign-in, navigation and `expect`, 10000; raise it on a loaded host), `--headed`, `--settle-ms`, `--slow-ms`, `--base-url`, `--api-url`, `--mock-url`, `--json`. Put flags after the route or steps argument.

Step vocabulary for `run`. Each step is one JSON object. Locators take `role` + `name` (exact by default; `"/regex/"` for a pattern), or `label`, `text`, `placeholder`, `testId`, `css`. Optional `within` (a nested locator), `nth`, `hasText`, and the ARIA states `selected`, `expanded`, `pressed`, `checked`. Locators match visible elements only, because inactive persisted panels keep hidden copies of controls (the Playground renders its `Search | Fetch` tabs in both composers); pass `"includeHidden": true` to match hidden ones:

| Step | Effect |
| --- | --- |
| `{"auth":"member"}` | switch to that signed-in user (one context per role) |
| `{"viewport":"1024x768"}` | resize every open page |
| `{"goto":"/p/{alpha}/usage"}` | navigate; `{alpha}` `{beta}` `{gamma}` `{run}` `{vp}` (current viewport width) expand |
| `{"click":L}` `{"hover":L}` `{"check":{...L,"value":true}}` | act on locator L |
| `{"fill":{...L,"value":"text"}}` | replace the field's value |
| `{"press":"Escape"}` or `{"press":{...L,"key":"Enter"}}` | keyboard |
| `{"select":{"combobox":"Provider","option":"Tavily"}}` | open a Polyweb `Select` and choose an option |
| `{"expect":L}` (+ `"value"`, `"count"`, `"enabled":true`) | wait until visible (default 10 s, `"timeout"` overrides) |
| `{"expectHidden":L}` | wait until absent or hidden |
| `{"expectUrl":"/p/{alpha}"}` `{"expectNotUrl":"/system/quotas"}` | exact path, path+query when it contains `?`, or `^regex` |
| `{"capture":"name"}` or `{"capture":{"name":"x","aria":false,"mask":[L]}}` | screenshot + ARIA snapshot + empty-name check |
| `{"mock":{"apply":"all-providers-down"}}` / `{"mock":{"clear":"..."}}` | provider-mock scenario presets via `/_mock/scenarios/<name>` |

Every step also accepts `label`, `timeout`, `optional` (a failure becomes a note), `always` (runs after an earlier failure), `firstViewportOnly` (journey: skip at later viewports, used for the throttled wrong-credentials login), and `allowHttp` (`[{"status":503,"url":"/search"}]`, `"5xx"` and `"4xx"` work, to expect API errors during that step).

Stable handles used across the map (all from `polyweb-ui/src`): the landmarks `navigation "Primary"` (Providers, Quotas, Models, Storage, Updates, Projects, Keys and pools, Account) and `navigation "Project"` (Overview, Playground, Activity, Usage, Providers, Settings, Members, API keys), and every page title as an `h2` heading (`PageHeader`). Tables are named by `aria-label`: `Projects`, `Activity`, `Usage totals`, `Cached entries`, `Cache volatility categories`, `Search provider order`, `Members`, `API keys`. The modal is `dialog "Trace detail"`, and trace views switch through `group "Trace detail views"` → `Results` / `Timeline`.

Caching verification surfaces (S1–S7):

| Surface | Route / tab | What to verify |
| --- | --- | --- |
| S1–S2 Playground | `/p/{alpha}/playground` | Search & Fetch cache provenance badges (`Cached`, tier, age, savings) and `Cache mode` control (`Auto` / `Live` / `Cached`) |
| S3–S4 Activity & Trace detail | `/p/{alpha}/activity` → `dialog "Trace detail"` | Cache status/savings tags on rows and cache provenance metadata in Summary & Timeline views |
| S5 Project Cache analytics | `/p/{alpha}/usage?window=30d#usage-cache` | Unified Usage dashboard (no tabs): cache KPIs in `Totals`, cached share in the timeline, `Spend and traffic` tier breakdown, `Cache volatility categories`, and `Cached entries` table (admin Pin, confirmed Delete, Sweep expired, Clear cache; member read-only); legacy `?tab=cache` scrolls to `#usage-cache` |
| S6 Project Cache policy | `/p/{alpha}/settings?tab=caching` | `Caching` tab core scope/TTLs, conditional Semantic matching thresholds, Category lifetimes, saved via single `SettingsSaveBar` |
| S7 System cache infrastructure | `/system/models`, `/system/storage` | Admin-only: Models holds embedding/reranker/classifier endpoints, vault key slots, `Test connection` probes, `Test query volatility` tester; Storage holds the vector store, cache retrieval policy with prerequisite chips, and capacity/maintenance; `/system/cache` redirects to `/system/storage?migrated=cache`; `--auth member` redirects away cleanly |

Built-in checks, recorded on every step (`fail` fails the step, `warn` is reported):

| Check | Severity |
| --- | --- |
| console errors, uncaught page exceptions, `[unhandledrejection]` | fail |
| API 4xx/5xx (method, path, status, first 300 bytes of the body) unless `allowHttp` matches | fail |
| failed (not aborted) API requests | fail |
| duplicate non-GET API requests within 1 s (double submit) | fail |
| duplicate GETs within 1 s, aborted requests (React StrictMode in dev) | warn |
| API responses slower than 2000 ms | warn |
| no settle within 8000 ms (lists in-flight URLs and loading text) | fail |
| nested or multiple `<main>` landmarks | fail |
| inactive (`data-closed`, `data-state=closed`, `hidden`, `aria-hidden`/transparent positioned, never `data-open`) layers intercepting points | fail |
| sidebar, `main`, and dialog controls cut off by a clipping ancestor or the viewport, or covered at their center (controls outside an open dialog are skipped; a disabled or `pointer-events:none` control is not occluded by its own ancestor) | fail |
| document or `<main>` horizontal overflow (`scrollWidth > clientWidth + 2`), with the widest culprits (an `absolute` box only counts as contained by an overflow ancestor at or above its containing block, so a stray `.sr-only` cell is named) | fail |
| unnamed button/link/tab/menuitem/switch/combobox/checkbox (capture steps; an unnamed line in the ARIA snapshot is confirmed against Chromium's AX tree, because the snapshot drops very long names) | fail |
| accessible name longer than 250 characters (capture steps) | warn |
| visible `undefined`, `NaN`, `[object Object]`, `Invalid Date`, `Traceback`, `RuntimeError`, `KeyError`, `AttributeError`, `TypeError`, `ValueError`, ... outside `pre`/`code` | fail |
| latency waterfall rows (`Provider latency waterfall`, `Trace trajectory`): label/track/value cells overlap, bars leave their track, labels overflow, label text spills under its status badge (`Firecrawl requestError`) | fail |
| waterfall label text cut by `overflow:hidden` without an ellipsis | warn |
| a control covered by an unrelated `position:fixed` overlay such as the toast stack | warn |

## Evidence

Each command writes to `--out` (default `/tmp/polyweb-verify-<YYYYMMDD-HHMMSS>/`):

- `report.json`: every step with section, viewport, auth, URL, settle time, findings (HTTP, console, invariants), and artifact paths. Its `summary.pass` is the verdict.
- `summary.md`: the same in readable form.
- `NNN-<capture>.png` and `NNN-<capture>.aria.yml`: the screenshot and the ARIA snapshot of each `capture` step. Strings shaped like `fs_live_…` API keys and JWTs are redacted from the snapshot.
- `NNN-FAILED-<step>.png`: the screen at a failed step.
- `video-<role>.webm` with `--video`: the whole drive for each signed-in role, at the viewport size.

The command prints `PASS|FAIL <command>: N steps, F failed, W warnings -> <dir>/report.json`. Exit codes: `0` pass, `1` findings, `2` usage or configuration error, `3` doctor failure.

Proof standards:

- Exercise the real user path: the Sign in form, sidebar links, buttons, and dialogs. Do not use API shortcuts, Redux state, or test-only endpoints. The mock is acceptable because it sits where the production provider boundary already is.
- Capture the action and the resulting state: a `capture` before and after the interaction, not only the final screen.
- Verify side effects in a second user-facing view. A search shows up as a new row in `Activity`. An issued API key appears in the `API keys` table and is `Revoked` after revoke. A provider-order change survives a fresh `goto`.
- Record the feature file, sub-feature ID, entry point, and viewport with each artifact. Report an unreachable path with the command you tried and the unmet precondition. Never count it as verified through another path.
- A `PASS` with warnings is a pass. Still read the warnings, because slow responses and duplicate GETs are real regressions when they are new.

## Before/after evidence for a PR

Every PR (any size, `XS`–`XXL`) that verifiably changes UI or user-visible dashboard behavior shows the behavior before and after in the running app with screenshots and video (`.agents/skills/pull-request-message`, section 8). Backend bugs that surface visibly in the dashboard (Playground results/errors, Activity traces, Usage, Quotas, Providers) should include visual proof when practical; pure backend/internal bug fixes with no visual surface change can instead provide a concrete before/after reproduction example or request/response transcript in the PR body or comment.

1. **Parallel stacks.** When several agents run stacks at once, each uses its own port slot N in its worktree `.env` (`POLYWEB_MCP_PORT=82N0`, `POLYWEB_API_PORT=82N1`, `POLYWEB_PROVIDER_MOCK_PORT=82N2`, `VITE_PORT=5174+N`) so stacks and Vite servers never collide.
2. **Before.** Check out the base commit (`origin/main`) in the worktree, start the stack, and drive the user path that shows the bug with `control-polyweb run steps.json --video --out <dir>/before`. Force provider failures with the mock scenarios (`{"mock":{"apply":...}}`). Seed what the bug needs through the dashboard or the mock; for state that has no UI, read the rows from the stack's mock-dev DB (for example `docker compose -p <project> exec api python -c ...` with `sqlite3`) and keep the output as text.
3. **After.** Check out the fix, restart the stack, and run the same `steps.json` with `--out <dir>/after`.
4. **Publish.** Commit the `.webm` and `.png` files (video under about 10 MB) to an orphan branch `pr-assets/<branch-with-dashes>`, push it, and embed the raw.githubusercontent.com links in the PR under **Before** and **After**, with one line on what to look at.
5. **Not reproducible?** Do not fix it blind. Record the steps you tried and the unmet precondition in the PR.

## Cleanup

Kill only what this run started, then confirm that the evidence survived:

```bash
control-polyweb cleanup                                    # clears mock scenarios this tool applied, removes /tmp/polyweb-verify-state/<VITE_PORT>
kill "$(cat /tmp/polyweb-verify-vite.pid)" && rm /tmp/polyweb-verify-vite.pid   # only if you started Vite in Launch
scripts/linux/stack.sh dev down                            # this worktree's dev project only; add -v to wipe the mock DB volume
ls /tmp/polyweb-verify-*/report.json                       # evidence stays
```

`cleanup` refuses while another `control-polyweb` holds the driver lock. It never deletes `/tmp/polyweb-verify-<ts>` evidence directories. API keys, projects, and pools created by a drive stay in the mock-dev DB until `down -v`. Mutating recipes revoke or discard what they create when the UI allows it.

## Helpers

- `scripts/control-polyweb.mjs` (executable, Node ≥ 20, ESM). `control-polyweb help` prints usage. It loads Playwright through `createRequire(polyweb-ui/package.json)` (`@playwright/test`, then `playwright`), so it works with the repo's existing install. If Chromium is missing, run `pnpm exec playwright install chromium` in `polyweb-ui`.
- Session state: `/tmp/polyweb-verify-state/<VITE_PORT>/{admin,member}.storage.json`. Override it with `POLYWEB_VERIFY_STATE_DIR`. The state is written back after every run because the refresh cookie rotates. `driver.lock` stops two drivers from replaying the same refresh cookie. `applied-scenarios.json` tracks mock faults for `cleanup`.
- Mock admin calls send `Authorization: Bearer $POLYWEB_PROVIDER_MOCK_ADMIN_TOKEN` when that variable is set in the env or `.env`. The token is never printed.
- Provider-mock CLI for state the UI cannot reach: `scripts/linux/stack.sh dev cli <polyweb-mock args>`, for example `fault list`, `scenario clear`, `parallel oauth approve ABCD-EFGH`, or `log tail --provider tavily`.
- Keep the map honest with `/maintain-verification-skill`.
