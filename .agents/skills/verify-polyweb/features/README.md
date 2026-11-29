# Polyweb verification map

This directory is the maintained source for verifying the user-facing behavior of the Polyweb dashboard. Read this index before you drive the app, then use the matching feature file as the recipe. `control-polyweb journey` drives one deterministic path through every file. The files list more entry points than the journey covers.

## Baseline preconditions

- The `dev` stack of this worktree runs: `scripts/linux/stack.sh dev up` (provider mock with fake keys, seeded `polyweb.mock-dev.db`).
- The UI dev server from this checkout runs at `http://localhost:<VITE_PORT>` (`cd polyweb-ui && pnpm dev`) and proxies to `POLYWEB_API_PORT`.
- `control-polyweb doctor` prints `doctor: healthy`: API health, mock seeded, ports owned by this worktree's Compose project, UI owned by this checkout, seeded login accepted.
- Seed data is unchanged from `scripts/seed_dev.py`: accounts `admin1@example.com` (system admin) and `user1@example.com` (Alpha/Beta member, STANDARD permissions), password `PolywebDev123!`. Projects `Alpha - Shared team`, `Beta - Single admin`, and `Gamma - Admins only`. Vault keys `dev-<provider>` own the Alpha pools, and `dev-keenable-keyless` and `dev-tavily-keyless` own the Beta pools.
- No mock fault scenario is applied (`doctor` check `mock-faults`, or `scripts/linux/stack.sh dev cli fault list` is empty).
- `control-polyweb` is the alias for `.agents/skills/verify-polyweb/scripts/control-polyweb.mjs` (see `SKILL.md`).
- Never drive an instance that this run did not health-check, and never drive `npd` or `pd`.

## Driving conventions

- Every `control-polyweb run` starts a fresh page. The signed-in session is reused, but the page state is not. Begin each recipe with a `goto`.
- Prefer ARIA roles and accessible names: `{"role":"button","name":"View details"}`. Scope ambiguous names with `within`. Both navigation landmarks have a `Providers` link, and `Search` is both a `tab` and the composer's submit `button`.
- Use the placeholders `{alpha}`, `{beta}`, `{gamma}` for project ids and `{run}` for a unique suffix. Never paste UUIDs from an earlier run, because `down -v` changes them.
- Use `--auth admin` unless a recipe says `member` or `none`.
- Treat every command as literal. Keep quoted names, JSON, and flags unchanged.
- Restore seeded data after a mutation: discard settings drafts, revoke issued keys, clear mock scenarios. Do not remove proof artifacts during cleanup.

## Proof and skip reporting

- Capture the user action and the resulting state with `capture` steps before and after the interaction, not only the final screen.
- UI proof is `report.json` with `summary.pass: true`, plus the `NNN-<name>.png` and `NNN-<name>.aria.yml` that show the Polyweb sidebar and the page heading.
- Mutation proof includes a second, read-only view of the stored value: a fresh `goto` of the page, or the Activity row for a call.
- Record the feature file, the sub-feature ID, the entry point, and the viewport with every artifact.
- Report an unreachable path with the attempted command and the unmet precondition (for example "no Parallel OAuth key in the vault").
- Do not report a skipped entry point as verified through a different path.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph that describes the user-visible behavior. It then uses exactly four H2 sections in this order.

1. `Sub-features` lists short IDs with one line for each behavior.
2. `How to get to it (user POV)` lists every user entry point.
3. `Driving it with control-polyweb` starts with `Preconditions:` and uses labeled bullets that pair each user action with an exact command and observable result.
4. `Gotchas` lists traps that can waste or invalidate a verification run.

Keep implementation details out of the map. Name only user paths, stable handles, required state, commands, and observable proof.

## Features

- [Auth and workspace](./auth-workspace.md) covers sign-in, registration, the protected-route redirect, the projects list and project creation, the account menu, legacy redirects, and permission gates. Journey section `auth-workspace`.
- [Playground](./playground.md) covers project search and fetch, routing modes (Auto, All providers, pinned provider), suggestions, results and inspector, the execution waterfall, and the View details trace popup. Journey section `playground`.
- [Activity and traces](./activity-traces.md) covers the trace list, Operation and Outcome filters, error rows, provider fan-out rows, and the Trace detail dialog with its Results and Timeline views. Journey section `activity`.
- [Usage and quotas](./usage-quotas.md) covers project usage totals and the system Quotas page (allowance cards, key balances, credit details, budgets). Journey section `usage-quotas`.
- [Providers, vault and pools](./providers-vault-pools.md) covers the project provider order, the system provider catalog and connection test, and Keys and pools (keys, pools, capacity, OAuth). Journey section `providers-vault`.
- [Project admin and API keys](./project-admin.md) covers the project overview, settings, members, and project API keys (issue, reveal, revoke). Journey section `project-admin`.
