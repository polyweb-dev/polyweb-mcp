---
name: verify-polyweb-formal
description: "Run and maintain Polyweb's TLA+ formal verification suite covering execution authority, pool/native budget reservation & failover, Parallel OAuth device flow & refresh CAS, and circuit breaker & rate-limit cooldown state machines. Use whenever editing execution.py, execution_authority.py, pool_budget.py, limit_repository.py, parallel_oauth.py, oauth_flow_guard.py, credential_oauth.py, oauth_grants.py, resilience.py, or rate_limits.py."
---

# Verify Polyweb Formal Models (TLA+ / TLC)

This project-local skill formally model-checks Polyweb's three highest-risk concurrent and stateful control paths using TLA+ and TLC (`tla2tools.jar` `v1.7.4`, SHA256 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`).

Read every TLC result (passing state graphs and failing shortest counterexample traces) alongside the plain-English Mermaid diagrams in `formal/tla/*.statechart.md` so operators and reviewers can act on findings without learning TLA+. (Upstream `pstack/skills/statechart` is not vendored in this repo to avoid ~10.6k lines of vendored TypeScript/Lean scripts; install it from `github.com/cursor/plugins` if you want automated `.tla` → Mermaid generation.) To bring these models back into sync after merges or edits that skipped this skill, run `/maintain-formal-verification-skill`.

- **Sync commit:** `47be2ef`
- **Rule:** Advance the sync commit above **only** after inspecting every diff to the covered files since `47be2ef`, confirming that every model action still matches one indivisible step in the real Python code, and re-running the verification suite.

## When to Use TLA+ vs. Lean 4 vs. Property-Based / Runtime Verification

- **TLA+ (active now):** Use for concurrent or asynchronous event orderings — locks, leases, retries, CAS transitions, timeouts, circuit breakers, OAuth polling/refresh races, and multi-actor shared state.
- **Lean 4 (intentionally deferred):** Use only when building a reusable, math-heavy core where unbounded input/size proofs matter (e.g., billing/credit conservation & rounding ledgers, `reciprocal_rank_fusion` monotonicity/determinism, or RBAC policy non-escalation algebra).
- **Hypothesis / fast-check (middle ground):** Reach for code-level PBT on pure Python/TS functions (pricing, RRF, URL dedup, RBAC, quota formatting) before investing in Lean 4 proofs.
- **Runtime & UI PBT (`verify-polyweb` + Bombadil):** Use for layout/overflow, accessibility, API error shapes, adapter field normalization, and end-to-end user journeys.

## Branch Integration Note (`feature/bug-fixes`)

The verification systems (strict lint gates, CRAP CI, `verify-polyweb`, Bombadil, and TLA+) live on the `feature/bug-fixes` integration branch. Land individual bug-fix PRs (Plane `POLYWEBMCP-73`–`POLYWEBMCP-93` and `#64`) **into `feature/bug-fixes`** first so every fix is verified against these gates before merging `feature/bug-fixes` into `main`.

## When a Change Touches Verified Code

Check whether your change modifies any of the covered files or functions below (or adds a new writer to the same tables/locks):

### 1. `ExecutionBudgetFailover` (`formal/tla/ExecutionBudgetFailover.tla`)
- **Statechart:** `formal/tla/ExecutionBudgetFailover.statechart.md`
- **Mutant:** `formal/tla/ExecutionBudgetFailoverMutant.tla` (splits atomic `reserve_with_window` SQL upsert into non-atomic check-then-act TOCTOU)
- **Covered files & functions:**
  - `src/polyweb/services/execution.py`: `_single` (L2109–2192), `_AttemptSeam._dispatch_current` (L2982–3028), `_reserve_current` (L3036–3052), `_reserve_budget` (L3054–3104), `_record_dispatch` (L3143–3158), `release` (L3160–3169), `_BudgetReservation._settle_pool_price` (L2760–2770)
  - `src/polyweb/services/execution_authority.py`: `DispatchGrant.finish` (L95–108), `_PoolQueue._next_grant` (L785–847), `_PoolQueue.complete` (L1014–1020), `ExecutionAuthority.ensure_borrowed` (L1202–1253), `ExecutionAuthority.record_dispatch` (L1364–1410)
  - `src/polyweb/persistence/execution_authority.py`: `ExecutionAuthorityRepository.acquire` (L257–388), `record_dispatch` (L521–570)
  - `src/polyweb/services/pool_budget.py`: `reserve_with_window` (L97–143), `release` (L153–170), `settle_actual` (L78–94)
  - `src/polyweb/persistence/limit_repository.py`: `reserve_attempt` (L1103–1203), `finalize` (L949–1010), `release` (L1012–1060), `_native_funds_denial` (L3631–3664)
  - `src/polyweb/services/monitoring.py`: `_CapacityCharger.finalize`, `_release_unsent`, `_resolve` (L664–759)
- **Bounds & assumptions:** 2 concurrent requests (`r1`, `r2`), `POOL_BUDGET_CAP = 2`, `REQ_COST = 1`, `NATIVE_CAP = 1`, `MAX_CONCURRENCY = 2`, `LEASE_TICKS = 1`, `MAX_TIME = 2`, up to 2 failover legs and 1 authority takeover. Assumes SQLite `BEGIN IMMEDIATE` and single-statement upserts are atomic. Excludes DRR weight ratios, `actual > reserved` post-hoc settlement adjustments, and fanout aggregation.

### 2. `ParallelOAuthLifecycle` (`formal/tla/ParallelOAuthLifecycle.tla`)
- **Statechart:** `formal/tla/ParallelOAuthLifecycle.statechart.md`
- **Mutant:** `formal/tla/ParallelOAuthLifecycleMutant.tla` (removes `token_generation == expected_token_generation` and `status != 'disconnected'` CAS guards in `record_tokens`)
- **Covered files & functions:**
  - `src/polyweb/services/parallel_oauth.py`: `ParallelOAuthClient.poll_token` (L267–292), `refresh_access_token` (L294–322), `_poll_error` (L372–386)
  - `src/polyweb/services/oauth_flow_guard.py`: `initiator_allowed` (L96–119), `end_unauthorized_oauth_flows` (L122–201), `_end` (L216–240)
  - `src/polyweb/services/credential_oauth.py`: `start` (L246–307), `poll` (L309–341), `disconnect` (L343–367), `refresh` (L369–435), `_claim_poll` (L441–465), `_complete` (L518–552), `_store_tokens` (L554–591), `_end_flow` (L593–626), `_mark_refresh_failed` (L639–654)
  - `src/polyweb/persistence/oauth_grants.py`: `begin_connect` (L267–325), `record_tokens` (L327–369), `mark_refresh_failed` (L371–402), `disconnect` (L404–447)
  - `src/polyweb/services/credentials.py`: `CredentialService._load_material` (L543–567)
- **Bounds & assumptions:** 2 concurrent polls (`p1`, `p2`), 2 concurrent refreshes (`rf1`, `rf2`), `POLL_INTERVAL = 1`, `MAX_TIME = 2`, `MAX_GEN = 8`. Assumes SQLite write transactions serialize each repository call while vendor HTTP runs outside transactions. Excludes secret-slot encryption internals, `DeviceSlowDown` backoff increments, and `VaultOAuthService.disconnect` pre-commit vendor revocation.

### 3. `CircuitBreakerRateLimit` (`formal/tla/CircuitBreakerRateLimit.tla`)
- **Statechart:** `formal/tla/CircuitBreakerRateLimit.statechart.md`
- **Mutant:** `formal/tla/CircuitBreakerRateLimitMutant.tla` (removes `now < opened_at + cooldown` guard in `_CircuitBreaker.begin`)
- **Covered files & functions:**
  - `src/polyweb/infrastructure/resilience.py`: `_CircuitBreaker.begin` (L441–456), `finish` (L458–480), `release` (L481–485), `_close` (L518–522), `_open` (L524–528), `ResilientRunner.run` (L596–620), `_attempt` (L634–726)
  - `src/polyweb/services/rate_limits.py`: `RateLimitService.admit` (L83–135), `record_vendor_cooldown` (L204–255), `_check_window` (L309–354), `_window_capacity` (L376–419)
  - `src/polyweb/persistence/limit_repository.py`: `_native_rate_denial` (L3553–3628)
- **Bounds & assumptions:** 3 symmetric workers (`w1`, `w2`, `w3` under `SYMMETRY WorkerPerms`), `THRESHOLD = 2`, `CB_COOLDOWN = 1`, `RL_COOLDOWN = 1`, `MAX_CALLS = 2`, `MAX_TIME = 2`. Assumes `async with self._lock` serializes `_CircuitBreaker` methods and `ResilientRunner.run` always executes its `finally: breaker.release(probe)`. Excludes jitter math, HTTP-date `Retry-After` parsing, and `RetryBudget` sharing.

## How to Run

### Locally via Docker (when Java is not installed on the host)
```bash
docker run --rm -v "$PWD:/work" -w /work eclipse-temurin:21-jre bash formal/tla/run-tlc.sh
```

### Locally with Java 21+ installed
```bash
bash formal/tla/run-tlc.sh
```

### On Woodpecker CI
Trigger the manual workflow `.woodpecker/formal-tla.yaml` (`workflow: "formal-tla"`). Reports and counterexample logs are written to `test_reports/formal-tla/` (including `summary.json`, `sany-*.log`, `tlc-*.log`, and `tlc-*-violation-*.log`) and uploaded to Gitea as package `polyweb-formal-tla`.

### Exit Codes of `formal/tla/run-tlc.sh`
- `0`: All SANY checks passed, all base model invariants held with zero deadlocks, and all 3 mutants were killed.
- `1`: SANY passed and all mutants were killed, **and** at least one faithful base model detected a real invariant violation in the current code (inspect `test_reports/formal-tla/summary.json` and `tlc-*-violation-*.log`).
- `2`: SANY syntax/semantic failure, TLC runtime/deadlock error, or a mutant survived (the check lost its ability to fail).

## Plain-English Invariants & Mutation Proof (at `47be2ef`)

| Model | Verified Passing Invariants | Violated Invariants (Real Bugs) | Mutant Killed By |
| :--- | :--- | :--- | :--- |
| `ExecutionBudgetFailover` (7,922 distinct states) | `PoolBudgetAtomicCap`, `NoLeakedSlotOnTerminal`, `FencedAuthorityExclusion`, `NoLeakedBudgetHold` | `NativeFundsCapRespected` | `ExecutionBudgetFailoverMutant` -> `PoolBudgetAtomicCap` (17 states) |
| `ParallelOAuthLifecycle` (7,419 distinct states) | `TokenGenerationMonotonic`, `DisconnectedNeverResurrected`, `ExpiredTokenNeverServed`, `RevokedInitiatorCannotConnect` | `ApprovedFlowNotKilledByConcurrentPoll`, `RefreshFailedNeverResurrected` | `ParallelOAuthLifecycleMutant` -> `DisconnectedNeverResurrected` (7 states) |
| `CircuitBreakerRateLimit` (66,438 distinct states) | `OpenCircuitRejectsDuringCooldown`, `BoundedFailuresWhenClosed`, `OpenCircuitStateConsistent` | `HalfOpenAtMostOneProbe`, `RateLimitRecoversAfterReset` | `CircuitBreakerRateLimitMutant` -> `OpenCircuitRejectsDuringCooldown` (2 states) |

## Real Bugs Discovered at `47be2ef` (Do Not Weaken Invariants)

1. **Native Funds Lease-Expiry Overspend (`NativeFundsCapRespected`)** — `src/polyweb/persistence/limit_repository.py:3654` (`_native_funds_denial`) filters active reservations by `LimitAdmissionRow.expires_at > _timestamp(admission.created_at)`, while `finalize()` (L958–959) debits any `state == "reserved"` row regardless of `expires_at`. A slow upstream call whose 300s lease elapses before settlement is ignored by `_native_funds_denial`, letting a second concurrent request pass admission and overspend `NativePoolRow.remaining`.
2. **Concurrent Poll Kills Approved Device Flow (`ApprovedFlowNotKilledByConcurrentPoll`)** — `src/polyweb/services/credential_oauth.py:309-341, 441-465, 593-626`: `_claim_poll` rate-limits only by `interval` and releases the transaction before vendor HTTP I/O. If Poll 1 awaits the vendor for `>= interval`, Poll 2 starts for the same `token_generation`. The vendor issues tokens to Poll 1 (consuming the single-use RFC 8628 device code) and returns `invalid_grant` (`DeviceCodeExpired`) to Poll 2; Poll 2 runs `_end_flow` and disconnects the grant, causing Poll 1's `_complete` CAS to fail (`FLOW_SUPERSEDED`) and revoke the freshly issued tokens.
3. **`mark_refresh_failed` Resurrection by Stale Refresh (`RefreshFailedNeverResurrected`)** — `src/polyweb/persistence/oauth_grants.py:353, 371-402` & `src/polyweb/services/credential_oauth.py:639-654`: `mark_refresh_failed` sets `status = 'refresh_failed'` and tombstones the generation's secret slots **without** incrementing `token_generation`, while `record_tokens` only checks `status != 'disconnected'`. A stale concurrent `refresh()` at the same generation passes CAS and overwrites `'refresh_failed'` back to `'connected'`.
4. **Half-Open Probe Claim Clobbered by `finally: release()` (`HalfOpenAtMostOneProbe`)** — `src/polyweb/infrastructure/resilience.py:468-471, 481-485, 619`: `_CircuitBreaker.finish()` clears `_probe_in_flight` before checking `probe.generation` and leaves `probe.holds_probe = True`; `ResilientRunner.run()`'s `finally:` unconditionally calls `breaker.release(probe)`, which clears `self._probe_in_flight = False` without checking `probe.generation == self._generation`. A finished probe's late `release()` clears a successor half-open probe's claim, admitting a second concurrent probe.
5. **Permanent Credential/Pool Lockout After Scoped Vendor 429 (`RateLimitRecoversAfterReset`)** — `src/polyweb/services/rate_limits.py:236-253, 394-408` & `src/polyweb/persistence/limit_repository.py:3578-3612`: `record_vendor_cooldown` stores a scoped `RateWindowObservationRow` with `remaining = 0` and `reset_at = attempted_at + retry_after`. Neither `_window_capacity` nor `_native_rate_denial` checks `reset_at <= now`, so every subsequent request is locally denied with 429 forever even after `reset_at` elapses.

## Telling a Real Bug from a Modeling Error & Updating Safely

1. **Replay every counterexample step-by-step against the real Python code.** Confirm each transition is actually reachable given SQLite transaction boundaries (`BEGIN IMMEDIATE`), `asyncio.Lock` scopes, and HTTP await points.
   - If a step in the trace is impossible in the real code, fix the `.tla` model (not the invariant) and explain what was wrong.
   - If every step can occur in the real code, it is a real bug: keep the invariant intact, report the counterexample in plain words with exact file/line references, and add a focused unit/integration regression test when fixing the product code.
2. **When product code fixes one of the real bugs or intentionally changes behavior:**
   - Update the matching action(s) in `formal/tla/<Model>.tla` from the code (not from what makes TLC pass).
   - Update `formal/tla/<Model>.statechart.md` and the coverage/findings tables in this skill.
   - Re-run `bash formal/tla/run-tlc.sh` (or via Docker) and confirm the fixed invariant now passes AND all `*Mutant.tla` checks are still killed.
   - Move the **Sync commit** at the top of this file forward to the new verified commit SHA.
