---
name: verify-polyweb-formal
description: "Run/maintain Polyweb's TLA+ formal suite (execution authority/budget/failover, cache singleflight/telemetry/vault CAS/L1-L2, Parallel OAuth, breaker/rate-limit, updater). Use when editing execution.py, execution_cache.py, execution_capacity.py, execution_authority.py, pool_budget.py, limit_repository.py, limit_strict.py, cache_service.py, cache_telemetry.py, cache_semantic.py, cache_admin.py, singleflight.py, parallel_oauth.py, oauth_flow_guard.py, credential_oauth.py, oauth_grants.py, resilience.py, rate_limits.py, or system_updates.py."
---

# Verify Polyweb Formal Models (TLA+ / TLC)

This project-local skill formally model-checks Polyweb's ten highest-risk concurrent and stateful control paths (plus 17 paired mutants) using TLA+ and TLC (`tla2tools.jar` `v1.7.4`, SHA256 `936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88`).

Covered files, AST-pinned symbols, governed state sinks (writer registry), and CI watch paths are declared in a single machine-checked manifest (`formal/tla/manifest.json`) and enforced on every PR by `scripts/ci/check_formal_drift.py`. Whenever you rename a covered symbol, add a new writer to a governed DB/vault sink, or add a model/mutant, update `formal/tla/manifest.json` (and `.woodpecker/formal-tla.yaml` if adding a new watched file).

Read every TLC result (passing state graphs and failing shortest counterexample traces) alongside the plain-English Mermaid diagrams in `formal/tla/*/*.statechart.md` so operators and reviewers can act on findings without learning TLA+. (Upstream `pstack/skills/statechart` is not vendored in this repo to avoid ~10.6k lines of vendored TypeScript/Lean scripts; install it from `github.com/cursor/plugins` if you want automated `.tla` → Mermaid generation.) To bring these models back into sync after merges or edits that skipped this skill, run `/maintain-formal-verification-skill`.

- **Sync commit:** `47be2ef`
- **Rule:** Advance the sync commit above **only** after inspecting every diff to the covered files since `47be2ef`, confirming that every model action still matches one indivisible step in the real Python code, and re-running the verification suite.

## When to Use TLA+ vs. Lean 4 vs. Property-Based / Runtime Verification

- **TLA+ (active now):** Use for concurrent or asynchronous event orderings — locks, leases, retries, CAS transitions, timeouts, circuit breakers, OAuth polling/refresh races, and multi-actor shared state.
- **Lean 4 (intentionally deferred):** Use only when building a reusable, math-heavy core where unbounded input/size proofs matter (e.g., billing/credit conservation & rounding ledgers, `reciprocal_rank_fusion` monotonicity/determinism, or RBAC policy non-escalation algebra).
- **Hypothesis / fast-check (middle ground):** Reach for code-level PBT on pure Python/TS functions (pricing, RRF, URL dedup, RBAC, quota formatting) before investing in Lean 4 proofs.
- **Runtime & UI PBT (`verify-polyweb` + Bombadil):** Use for layout/overflow, accessibility, API error shapes, adapter field normalization, and end-to-end user journeys.

## When a Change Touches Verified Code

Check whether your change modifies any of the covered files or functions below (or adds a new writer to the same tables/locks):

### 1. `ExecutionBudgetFailover` (`formal/tla/execution/ExecutionBudgetFailover.tla`)
- **Statechart:** `formal/tla/execution/ExecutionBudgetFailover.statechart.md`
- **Mutants:** `formal/tla/execution/ExecutionBudgetFailoverMutant.tla` (`PoolBudgetAtomicCap`), `formal/tla/execution/ExecutionBudgetFailoverCancelMutant.tla` (`NoLeakedCapacityOnCancel`), and `formal/tla/execution/ExecutionBudgetFailoverCacheMutant.tla` (`CacheHitZeroCapacityCost`)
- **Covered files & functions:**
  - `src/polyweb/services/execution_cache.py`: `_prepare_cache_dispatch`, `run_cached_search`, `run_cached_fetch` (pre-admission usability & zero-cost cache hit gate)
  - `src/polyweb/services/execution.py`: `_single` (L1528–1592), `_AttemptSeam._dispatch_current` (L2322–2368), `_reserve_current` (L2376–2392), `_reserve_budget` (L2394–2444), `_record_dispatch` (L2483–2498), `release` (L2500–2508)
  - `src/polyweb/services/execution_legs.py`: `_failover_leg`
  - `src/polyweb/services/execution_capacity.py`: `_BudgetReservation._settle_pool_price` (L254–264)
  - `src/polyweb/services/execution_authority.py`: `DispatchGrant.finish` (L95–108), `_PoolQueue._next_grant` (L820–882), `_PoolQueue.complete` (L1049–1055), `ExecutionAuthority.ensure_borrowed` (L1237–1287), `ExecutionAuthority.record_dispatch` (L1399–1444)
  - `src/polyweb/persistence/execution_authority.py`: `ExecutionAuthorityRepository.acquire` (L257–388), `record_dispatch` (L521–570)
  - `src/polyweb/services/pool_budget.py`: `reserve_with_window` (L97–143), `release` (L153–170), `settle_actual` (L78–94)
  - `src/polyweb/persistence/limit_repository.py`: `reserve_attempt` (L837–937), `finalize` (L683–744), `release` (L746–794), `_native_funds_denial` (L2554–2587)
  - `src/polyweb/persistence/limit_strict.py`: `_open_reserved_count` (L584–634)
  - `src/polyweb/services/monitoring.py`: `_CapacityCharger.finalize`, `_release_unsent`, `_resolve` (L621–715)
- **Bounds & assumptions:** 2 concurrent requests (`r1`, `r2`), `POOL_BUDGET_CAP = 2`, `REQ_COST = 1`, `NATIVE_CAP = 1`, `MAX_CONCURRENCY = 2`, `LEASE_TICKS = 1`, `MAX_TIME = 2`, up to 2 failover legs and 1 authority takeover. Assumes SQLite `BEGIN IMMEDIATE` and single-statement upserts are atomic. Excludes DRR weight ratios, `actual > reserved` post-hoc settlement adjustments, and fanout aggregation.

### 2. `ParallelOAuthLifecycle` (`formal/tla/oauth/ParallelOAuthLifecycle.tla`)
- **Statechart:** `formal/tla/oauth/ParallelOAuthLifecycle.statechart.md`
- **Mutant:** `formal/tla/oauth/ParallelOAuthLifecycleMutant.tla` (removes `token_generation == expected_token_generation` and `status != 'disconnected'` CAS guards in `record_tokens`)
- **Covered files & functions:**
  - `src/polyweb/services/parallel_oauth.py`: `ParallelOAuthClient.poll_token` (L267–292), `refresh_access_token` (L294–322), `_poll_error` (L372–386)
  - `src/polyweb/services/oauth_flow_guard.py`: `initiator_allowed` (L96–119), `end_unauthorized_oauth_flows` (L122–178), `_end` (L265–289)
  - `src/polyweb/services/credential_oauth.py`: `start` (L255–316), `poll` (L318–350), `disconnect` (L352–376), `refresh` (L378–426), `_refresh_state` (L428–445), `_claim_poll` (L451–474), `_complete` (L528–562), `_store_tokens` (L564–601), `_end_flow` (L603–636), `_mark_refresh_failed` (L649–664)
  - `src/polyweb/persistence/oauth_grants.py`: `begin_connect` (L267–325), `record_tokens` (L327–369), `mark_refresh_failed` (L371–402), `disconnect` (L404–447)
  - `src/polyweb/services/credentials.py`: `CredentialService._load_material` (L543–567)
- **Bounds & assumptions:** 2 concurrent polls (`p1`, `p2`), 2 concurrent refreshes (`rf1`, `rf2`), `POLL_INTERVAL = 1`, `MAX_TIME = 2`, `MAX_GEN = 8`. Assumes SQLite write transactions serialize each repository call while vendor HTTP runs outside transactions. Excludes secret-slot encryption internals, `DeviceSlowDown` backoff increments, and `VaultOAuthService.disconnect` pre-commit vendor revocation.

### 3. `CircuitBreakerRateLimit` (`formal/tla/resilience/CircuitBreakerRateLimit.tla`)
- **Statechart:** `formal/tla/resilience/CircuitBreakerRateLimit.statechart.md`
- **Mutant:** `formal/tla/resilience/CircuitBreakerRateLimitMutant.tla` (removes `now < opened_at + cooldown` guard in `_CircuitBreaker.begin`)
- **Covered files & functions:**
  - `src/polyweb/infrastructure/resilience.py`: `_CircuitBreaker.begin` (L455–470), `finish` (L472–493), `release` (L495–499), `_close` (L532–536), `_open` (L538–542), `ResilientRunner.run` (L635–658), `_attempt` (L673–706), `_dispatch_once` (L708–755)
  - `src/polyweb/services/rate_limits.py`: `RateLimitService.admit` (L83–135), `record_vendor_cooldown` (L204–255), `_check_window` (L309–354), `_window_capacity` (L376–419)
  - `src/polyweb/persistence/limit_repository.py`: `_native_rate_denial` (L2476–2551)
- **Bounds & assumptions:** 3 symmetric workers (`w1`, `w2`, `w3` under `SYMMETRY WorkerPerms`), `THRESHOLD = 2`, `CB_COOLDOWN = 1`, `RL_COOLDOWN = 1`, `MAX_CALLS = 2`, `MAX_TIME = 2`. Assumes `async with self._lock` serializes `_CircuitBreaker` methods and `ResilientRunner.run` always executes its `finally: breaker.release(probe)`. Excludes jitter math, HTTP-date `Retry-After` parsing, and `RetryBudget` sharing.

### 4. `ReleaseUpdater` (`formal/tla/updater/ReleaseUpdater.tla`)
- **Statechart:** `formal/tla/updater/ReleaseUpdater.statechart.md`
- **Mutant:** `formal/tla/updater/ReleaseUpdaterMutant.tla` (`NoAutoRestoreAfterExposure`)

### 5. `CacheSingleFlightCoalescing` (`formal/tla/cache/CacheSingleFlightCoalescing.tla`)
- **Statechart:** `formal/tla/cache/CacheSingleFlightCoalescing.statechart.md`
- **Mutant:** `formal/tla/cache/CacheSingleFlightCoalescingMutant.tla` (`NoBypassCoalesce` / `NoDroppedWriteThroughOnLeaderCancel`)
- **Covered files & functions:** `src/polyweb/infrastructure/singleflight.py` (`SingleFlightCoalescer.do` leader/follower coalescing, cancellation, and cleanup; `SingleFlightCoalescer.aclose` drain behavior is verified by unit tests) and downstream `CacheService` singleflight protocol contract.

### 6. `CacheTelemetryFlushLifecycle` (`formal/tla/cache/CacheTelemetryFlushLifecycle.tla`)
- **Statechart:** `formal/tla/cache/CacheTelemetryFlushLifecycle.statechart.md`
- **Mutants:**
  - `formal/tla/cache/CacheTelemetryFlushLifecycleMutant.tla` (`NoLostTelemetryOnClose` — cancels active `_flush_task` mid-write)
  - `formal/tla/cache/CacheTelemetryFlushUnlockMutant.tla` (`NoStaleReadAfterFlush` — omits `_flush_lock` in `flush()`)
  - `formal/tla/cache/CacheTelemetryFlushOrphanMutant.tla` (`NoOrphanFlushAfterClose` — omits `if self._closed:` in post-close enqueue)
- **Covered files & functions:**
  - `src/polyweb/services/cache_telemetry.py`: `CacheTelemetryBatcher` (`record_event`, `record_usage`, `record_exact_touch`, `record_document_touch`, `_enqueue_flush`, `_flush_loop`, `_ensure_drain_task`, `_drain_batch`, `flush`, `aclose`)
  - `src/polyweb/persistence/storage.py`: `SQLiteRepository.record_usage_batch`
  - `src/polyweb/persistence/cache/sqlite_store.py`: `SQLiteCacheStore` (`record_events_batch`, `touch_exact_batch`, `touch_document_batch`)
- **Bounds & assumptions:** `MAX_EVENTS = 3`, single event-loop thread, atomic buffer swap before `await`, per-sink error isolation. Excludes bounded-buffer overflow drops (`TelemetryDropStats`, verified by unit tests) and SQLite WAL lock contention internals.

### 7. `CacheAdminVaultCAS` (`formal/tla/cache/CacheAdminVaultCAS.tla`)
- **Statechart:** `formal/tla/cache/CacheAdminVaultCAS.statechart.md`
- **Mutant:** `formal/tla/cache/CacheAdminVaultCASMutant.tla` (`NoVaultDesyncOnCASConflict` / `NoUnauthorizedVaultMutation` / `NoCrossEndpointSecretMismatch` — writes vault slot before auth/CAS and skips tombstoning on origin change)
- **Covered files & functions:**
  - `src/polyweb/services/cache_admin.py`: `update_system_cache_config`, `vault_slot_name`, `resolve_probe_secret`
  - `src/polyweb/services/cache_admin_probes.py`: `test_connection`, `classify_query`
  - `src/polyweb/services/settings.py`: `SettingsService.update_system_settings` (atomic `BEGIN IMMEDIATE` `before_commit` hook)
  - `src/polyweb/services/cache_semantic.py`: `SemanticCacheEngine._secret` (immutable revision-scoped slot reader)
- **Bounds & assumptions:** 2 actors (`admin`, `readonly`), 2 endpoints (`A`, `B`), `MAX_REV = 4`, split two-step runtime reader and same-origin connection probes.

### 7b. `VaultCAS` (`formal/tla/vault/VaultCAS.tla`)
- **Statechart:** `formal/tla/vault/VaultCAS.statechart.md`
- **Mutants:**
  - `formal/tla/vault/VaultCASMutant.tla` (`NoSilentCrossNamespaceOverwrite` — checks only primary namespace revision on cross-namespace writes, silently overwriting a stale `cache` sibling)
  - `formal/tla/vault/VaultCASUnpairedBumpMutant.tla` (`NoVaultDesyncOnCASConflict` — increments `vault_revision` on a `noop_meta` edit without a vault slot hook)
- **Covered files & functions:**
  - `src/polyweb/infrastructure/encrypted_store.py`: `EncryptedDbSecretStore.encrypt_slot`, `write_preencrypted_slot_in_session`, `has_active_secret_slot_row`
  - `src/polyweb/services/secret_slots.py`: `SecretSlotService` (`prepare_plan`, `resolve_plan_in_session`, `apply_plan_in_session`, `resolve_same_origin_secret`)
  - `src/polyweb/services/settings.py`: `SettingsService` (`run_system_transaction`, `apply_system_settings_in_session`, `verify_namespace_revisions_in_session`, `cas_namespace_in_session`)
  - `src/polyweb/services/cache_admin.py`: `update_system_cache_config`, `resolve_probe_secret`
- **Bounds & assumptions:** 3 actors (`admin1`, `admin2`, `readonly`), 3 namespaces (`cache`, `storage`, `models`), single- and cross-namespace target sets (`storage+cache`, `models+cache`), `MaxRev = 2`, pre-encryption outside `BEGIN IMMEDIATE`, split two-step runtime reader, and same-origin probes.

### 8. `CacheMultiStoreLifecycle` (`formal/tla/cache/CacheMultiStoreLifecycle.tla`)
- **Statechart:** `formal/tla/cache/CacheMultiStoreLifecycle.statechart.md`
- **Mutant:** `formal/tla/cache/CacheMultiStoreLifecycleMutant.tla` (`NoStaleDeleteOfNewerVersion` — drops `expected_entry_version` CAS guard in async Jev delete)
- **Covered files & functions:**
  - `src/polyweb/services/cache_semantic.py`: `_reclassify_entry`, `_index_entry`, `_upsert_guarded`, `_key_guard`, `schedule_index`, `schedule_invalidate`, `aclose`
  - `src/polyweb/persistence/cache/sqlite_store.py`: `put_exact`, `delete_exact_by_key`, `update_exact_classification`, `set_entry_pinned`
  - `src/polyweb/persistence/cache/sqlite_maintenance.py`: `SQLiteCacheMaintenance.set_entry_pinned`
  - `src/polyweb/persistence/cache/sqlite_vec_store.py` & `qdrant_store.py`: `upsert_pointer`, `delete_if_version`, `delete_by_keys`
- **Bounds & assumptions:** 2 concurrent background workers (`w1`, `w2`), `MAX_VER = 3`, monotonic `entry_version` CAS (`TLA-06`) and per-key upsert serialization.

### 9. `StrictDispatchRelease` (`formal/tla/execution/StrictDispatchRelease.tla`)
- **Statechart:** `formal/tla/execution/StrictDispatchRelease.statechart.md`
- **Mutant:** `formal/tla/execution/StrictDispatchReleaseMutant.tla` (`SentDebitsSurvive` — pre-fix POLYWEBMCP-101 bug deleting parent `d0` instead of the unsent `#d<n>` child)
- **Covered files & functions:** `src/polyweb/persistence/limit_repository.py` (`reserve_strict`, `charge_strict_dispatch`, `complete_dispatch`, `release_strict`, `settle_strict`), `src/polyweb/persistence/limit_strict.py` (`StrictReservation`, `_open_reserved_count`), and `src/polyweb/services/monitoring.py` (`_CapacityCharger.end`, `_release_unsent`, `finalize`).
- **Bounds & assumptions:** `MAX_RETRIES = 2` (`d0`, `#d1`, `#d2`), `WINDOW = 2`, `MAX_TIME = 3`; SQLite `BEGIN IMMEDIATE` serializes each repository call.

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
- `0`: All SANY checks passed, all 17 mutants were killed, zero unexpected invariant violations occurred, and every tracked open finding under `formal/tla/known-findings/<Model>.<Invariant>.txt` still matches reality (no stale xfail markers).
- `1`: SANY passed and all mutants were killed, **and** either an untracked invariant was violated (regression) or a tracked marker in `formal/tla/known-findings/` now passes (strict xpass — delete that marker file in the PR that fixes the bug so it can never regress).
- `2`: SANY syntax/semantic failure, TLC runtime/deadlock error, or a mutant survived (the check lost its ability to fail).

> **Live open-finding tracking:** Open bugs discovered by TLC are tracked one-file-per-invariant under `formal/tla/known-findings/<Model>.<Invariant>.txt` (so parallel bug-fix PRs each delete only their own marker file without merge conflicts). The baseline table below records the initial `47be2ef` discovery snapshot and does not need to be edited by each individual fix PR.

## Plain-English Invariants & Mutation Proof (at `47be2ef`)

| Model | Verified Passing Invariants | Violated Invariants (Real Bugs) | Mutant Killed By |
| :--- | :--- | :--- | :--- |
| `ExecutionBudgetFailover` (7,922 distinct states) | `PoolBudgetAtomicCap`, `NoLeakedSlotOnTerminal`, `FencedAuthorityExclusion`, `NoLeakedBudgetHold` | `NativeFundsCapRespected` | `ExecutionBudgetFailoverMutant` -> `PoolBudgetAtomicCap` (17 states) |
| `ParallelOAuthLifecycle` (7,419 distinct states) | `TokenGenerationMonotonic`, `DisconnectedNeverResurrected`, `ExpiredTokenNeverServed`, `RevokedInitiatorCannotConnect` | `ApprovedFlowNotKilledByConcurrentPoll`, `RefreshFailedNeverResurrected` | `ParallelOAuthLifecycleMutant` -> `DisconnectedNeverResurrected` (7 states) |
| `CircuitBreakerRateLimit` (66,438 distinct states) | `OpenCircuitRejectsDuringCooldown`, `BoundedFailuresWhenClosed`, `OpenCircuitStateConsistent` | `HalfOpenAtMostOneProbe`, `RateLimitRecoversAfterReset` | `CircuitBreakerRateLimitMutant` -> `OpenCircuitRejectsDuringCooldown` (2 states) |

## Real Bugs Discovered at `47be2ef` (Do Not Weaken Invariants)

1. **Native Funds Lease-Expiry Overspend (`NativeFundsCapRespected`)** — `src/polyweb/persistence/limit_repository.py:2577` (`_native_funds_denial`) filters active reservations by `LimitAdmissionRow.expires_at > _timestamp(admission.created_at)`, while `finalize()` (L693) debits any `state == "reserved"` row regardless of `expires_at`. A slow upstream call whose 300s lease elapses before settlement is ignored by `_native_funds_denial`, letting a second concurrent request pass admission and overspend `NativePoolRow.remaining`.
2. **Concurrent Poll Kills Approved Device Flow (`ApprovedFlowNotKilledByConcurrentPoll`)** — `src/polyweb/services/credential_oauth.py:318-350, 451-474, 603-636`: `_claim_poll` rate-limits only by `interval` and releases the transaction before vendor HTTP I/O. If Poll 1 awaits the vendor for `>= interval`, Poll 2 starts for the same `token_generation`. The vendor issues tokens to Poll 1 (consuming the single-use RFC 8628 device code) and returns `invalid_grant` (`DeviceCodeExpired`) to Poll 2; Poll 2 runs `_end_flow` and disconnects the grant, causing Poll 1's `_complete` CAS to fail (`FLOW_SUPERSEDED`) and revoke the freshly issued tokens.
3. **`mark_refresh_failed` Resurrection by Stale Refresh (`RefreshFailedNeverResurrected`)** — `src/polyweb/persistence/oauth_grants.py:353, 371-402` & `src/polyweb/services/credential_oauth.py:649-664`: `mark_refresh_failed` sets `status = 'refresh_failed'` and tombstones the generation's secret slots **without** incrementing `token_generation`, while `record_tokens` only checks `status != 'disconnected'`. A stale concurrent `refresh()` at the same generation passes CAS and overwrites `'refresh_failed'` back to `'connected'`.
4. **Half-Open Probe Claim Clobbered by `finally: release()` (`HalfOpenAtMostOneProbe`)** — `src/polyweb/infrastructure/resilience.py:482-485, 495-499, 658`: `_CircuitBreaker.finish()` clears `_probe_in_flight` before checking `probe.generation` and leaves `probe.holds_probe = True`; `ResilientRunner.run()`'s `finally:` unconditionally calls `breaker.release(probe)`, which clears `self._probe_in_flight = False` without checking `probe.generation == self._generation`. A finished probe's late `release()` clears a successor half-open probe's claim, admitting a second concurrent probe.
5. **Permanent Credential/Pool Lockout After Scoped Vendor 429 (`RateLimitRecoversAfterReset`)** — `src/polyweb/services/rate_limits.py:236-253, 394-408` & `src/polyweb/persistence/limit_repository.py:2501-2535`: `record_vendor_cooldown` stores a scoped `RateWindowObservationRow` with `remaining = 0` and `reset_at = attempted_at + retry_after`. Neither `_window_capacity` nor `_native_rate_denial` checks `reset_at <= now`, so every subsequent request is locally denied with 429 forever even after `reset_at` elapses.

## Telling a Real Bug from a Modeling Error & Updating Safely

1. **Replay every counterexample step-by-step against the real Python code.** Confirm each transition is actually reachable given SQLite transaction boundaries (`BEGIN IMMEDIATE`), `asyncio.Lock` scopes, and HTTP await points.
   - If a step in the trace is impossible in the real code, fix the `.tla` model (not the invariant) and explain what was wrong.
   - If every step can occur in the real code, it is a real bug: keep the invariant intact, report the counterexample in plain words with exact file/line references, and add a focused unit/integration regression test when fixing the product code.
2. **When product code fixes one of the real bugs or intentionally changes behavior:**
   - Update the matching action(s) in `formal/tla/<domain>/<Model>.tla` from the code (not from what makes TLC pass).
   - Delete the matching `formal/tla/known-findings/<Model>.<Invariant>.txt` marker file so `run-tlc.sh` permanently enforces the fixed invariant.
   - Update `formal/tla/<domain>/<Model>.statechart.md` with the fix details.
   - Re-run `bash formal/tla/run-tlc.sh` (or via Docker) and confirm exit `0` with the fixed invariant passing AND all `*Mutant.tla` checks still killed.
