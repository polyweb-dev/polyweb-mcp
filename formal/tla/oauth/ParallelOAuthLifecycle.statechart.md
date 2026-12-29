# Parallel OAuth Token Refresh & Device Flow Guard

- **Spec:** [`formal/tla/oauth/ParallelOAuthLifecycle.tla`](ParallelOAuthLifecycle.tla) ([`.cfg`](ParallelOAuthLifecycle.cfg))
- **Mutant:** [`formal/tla/oauth/ParallelOAuthLifecycleMutant.tla`](ParallelOAuthLifecycleMutant.tla) ([`.cfg`](ParallelOAuthLifecycleMutant.cfg))
- **Sync commit:** `47be2ef`
- **TLC result:** Main model verified across 107,727 distinct / 419,808 generated states in pipeline #4195 at 0e118c6b. The main model and bounds are unchanged here. The tightened lease-lapse probe awaits fresh CI.

## Covered Code

- `src/polyweb/services/parallel_oauth.py`: `ParallelOAuthClient.poll_token` (lines 267–292), `refresh_access_token` (lines 294–322), `_poll_error` (lines 372–386)
- `src/polyweb/services/oauth_flow_guard.py`: `initiator_allowed` (lines 96–119), `end_unauthorized_oauth_flows` (lines 122–178), `_end` (lines 265–289)
- `src/polyweb/services/credential_oauth.py`: `start` (lines 255–316), `poll` (lines 318–350), `disconnect` (lines 352–376), `refresh` (lines 378–426), `_refresh_state` (lines 428–445), `_claim_poll` (lines 451–474), `_complete` (lines 528–562), `_store_tokens` (lines 564–601), `_end_flow` (lines 603–636), `_mark_refresh_failed` (lines 649–664)
- `src/polyweb/persistence/oauth_grants.py`: `begin_connect` (lines 267–325), `record_tokens` (lines 327–373), `mark_refresh_failed` (lines 375–412), `disconnect` (lines 414–457)
- `src/polyweb/services/credentials.py`: `CredentialService.system_materials` (lines 516–561), `_load_material` (lines 588–612), `_oauth_refresh_due` (lines 614–635), `_refresh_oauth` (lines 637–650)
- `src/polyweb/services/oauth_refresh.py`: `VaultOAuthRefresher.__call__` (lines 66–96; one coalesced refresh per credential that re-checks the token is still due, so concurrent balance polls never present a rotated refresh token twice)

## Statechart

```mermaid
stateDiagram-v2
    [*] --> Disconnected
    Disconnected --> Pending : start() begins device flow (tokenGen + 1)
    Pending --> Connected : poll() vendor approves & CAS succeeds (tokenGen + 1)
    Pending --> Disconnected : disconnect() / revoke initiator / poll _end_flow (tokenGen + 1)
    Connected --> Connected : refresh() succeeds & CAS advances tokenGen
    Connected --> RefreshFailed : refresh() gets invalid_grant (tokenGen + 1)
    RefreshFailed --> Pending : start() begins a new device flow (tokenGen + 1)
    Connected --> Disconnected : disconnect() (tokenGen + 1)
    RefreshFailed --> Disconnected : disconnect() (tokenGen + 1)
```

## Invariants & User Harm

| Invariant | Plain-English Promise | User Harm if Broken | Status |
| :--- | :--- | :--- | :--- |
| `TokenGenerationMonotonic` | `credential_oauth_grants.token_generation` never decreases. | Secret slot names collide and overwrite newer tokens with older ones. | **PASS** |
| `DisconnectedNeverResurrected` | Once a grant is disconnected, no in-flight `poll()` or `refresh()` can move it back to `connected`. | A disconnected credential silently reconnects without user authorization. | **PASS** (verified across 7,259 states; mutant killed in 7 states) |
| `ExpiredTokenNeverServed` | `CredentialService._load_material` never serves an access token when `status != connected` or `access_expires_at <= now`. | Execution attempts send expired or revoked OAuth bearer tokens to Parallel. | **PASS** |
| `RevokedInitiatorCannotConnect` | A pending device flow whose initiator lost permission cannot transition to `connected`. | A removed/suspended user completes an OAuth connection after losing access. | **PASS** |
| `ApprovedFlowNotKilledByConcurrentPoll` | A user-approved device flow whose vendor token exchange succeeded is not disconnected and revoked by a concurrent `poll()` racing on the same single-use RFC 8628 device code. | A user approves OAuth login, yet Polyweb disconnects the credential and revokes the freshly issued tokens, forcing the user to start over. | **PASS** (lease history persists for the flow generation) |
| `RefreshFailedNeverResurrected` | A grant marked `refresh_failed` (with its generation's slots tombstoned) is never overwritten directly back to `connected` by a stale concurrent refresh at the same generation. | A revoked/unpaired credential silently flips back to `connected` with stale/revoked tokens instead of staying `refresh_failed`. | **PASS** (fixed in POLYWEBMCP-77; verified across 7,259 distinct / 24,876 generated states) |

## Real Bugs Found (TLC Shortest Counterexamples)

### Bug 2 (FIXED, POLYWEBMCP-76): Concurrent Poll Destroyed an Approved Device Flow (`src/polyweb/services/credential_oauth.py:318-350, 451-474, 603-636`)

- **Rule broken:** `ApprovedFlowNotKilledByConcurrentPoll`
- **Root cause:** `_claim_poll` (`credential_oauth.py:451-474`) rate-limits polls by `interval` via `RuntimeSettingRow`, then commits and releases the transaction before calling `vendor.poll_token()`. If Poll 1's vendor HTTP call takes `>= interval` seconds, Poll 2 passes `_claim_poll` for the same `token_generation`. RFC 8628 device codes are single-use: the vendor issues tokens to Poll 1 and returns HTTP 400 `invalid_grant` (`DeviceCodeExpired`) to Poll 2. If Poll 2 runs `_end_flow` (`credential_oauth.py:603-636`) before Poll 1 runs `_complete`, Poll 2 disconnects the grant and increments `token_generation`; Poll 1 then fails CAS (`FLOW_SUPERSEDED`) and revokes the user's freshly issued tokens (`credential_oauth.py:558`).
- **Fix:** A live lease blocks other vendor polls. When a poll takes over an expired lease, the service records the lapse in the generation's pacing row. Clearing the current lease on pending, slow-down or transient outcomes preserves that history. Later polls treat an ambiguous invalid_grant as pending until the flow deadline. A poll that observed no lapse must still own its lease to end the flow. A poll with valid tokens can complete through the generation CAS even after its lease expires.
- **Three-poll check:** With lease release modeled and three polls configured, TLC reproduced the invariant failure before lease history was persisted. All seven invariants passed after the change.
- **Shortest TLC counterexample before the fix (9 states):**
  1. `StartFlow` -> `grantStatus = "pending"`, `tokenGen = 1`.
  2. `ClaimPoll(p1)` at `now = 0` -> `p1` starts vendor `poll_token`.
  3. `TickClock` -> `now = 1` (`POLL_INTERVAL` elapsed while `p1` awaits vendor HTTP).
  4. `ClaimPoll(p2)` at `now = 1` -> `p2` ALSO claims `tokenGen = 1` and starts vendor `poll_token`.
  5. `VendorApprovePoll(p1)` -> vendor consumes single-use device code and returns valid tokens to `p1`.
  6. `VendorRejectConsumedPoll(p2)` -> vendor rejects `p2` with `invalid_grant` (`DeviceCodeExpired`).
  7. `PollEndFlow(p2)` -> `grants.disconnect(expected_token_generation=1)` succeeds (`grantStatus = "disconnected"`, `tokenGen = 2`).
  8. `PollComplete(p1)` -> `record_tokens(expected_token_generation=1)` fails CAS (`FLOW_SUPERSEDED`) and revokes `p1`'s freshly approved tokens (`approvedFlowKilled = TRUE`).

### Bug 3 (FIXED, POLYWEBMCP-77): `mark_refresh_failed` Did Not Bump `token_generation`, Letting Stale Refresh Resurrect `refresh_failed` (`src/polyweb/persistence/oauth_grants.py:327-412` & `src/polyweb/services/credential_oauth.py:649-664`)

- **Fix:** `mark_refresh_failed` now advances `token_generation` with the status change (like `disconnect`), and `record_tokens` additionally requires `status NOT IN ('disconnected', 'refresh_failed')`. Only a new `begin_connect` leaves `refresh_failed`. In the model, `RefreshMarkFailed` bumps `tokenGen` and `RefreshStoreTokens`/`PollComplete` exclude `"refresh_failed"`; the counterexample below is still reachable up to step 4 (TLC reaches `grantStatus = "refresh_failed"`, `tokenGen = 3` with `rf1` holding generation-2 tokens), and step 5 now fails the CAS. Regression tests: `tests/integration/services/test_credential_oauth.py::test_stale_refresh_never_resurrects_a_refresh_failed_grant` and `tests/integration/persistence/test_oauth_grants.py::test_refresh_failed_is_never_restored_by_record_tokens`.
- **Pre-fix analysis:**

- **Rule broken:** `RefreshFailedNeverResurrected`
- **Root cause:** `CredentialOAuthGrantRepository.mark_refresh_failed` (`oauth_grants.py:371-402`) transitions `status` to `'refresh_failed'` and `_mark_refresh_failed` (`credential_oauth.py:662`) tombstones all secret slots at `grant.token_generation`, **without incrementing `token_generation`**. Meanwhile `record_tokens` (`oauth_grants.py:352-353`) only checks `token_generation == expected_token_generation` AND `status != 'disconnected'` (it does NOT exclude `'refresh_failed'`). A concurrent stale `refresh()` that read the same `token_generation` before `mark_refresh_failed` committed therefore passes CAS and moves the grant from `'refresh_failed'` directly back to `'connected'`.
- **Shortest TLC counterexample (11 states):**
  1. `StartFlow` -> `ClaimPoll(p1)` -> `VendorApprovePoll(p1)` -> `PollComplete(p1)` -> `grantStatus = "connected"`, `tokenGen = 2`.
  2. `RefreshRead(rf1)` and `RefreshRead(rf2)` both read `tokenGen = 2`.
  3. `RefreshVendorSuccess(rf1)` receives tokens; `RefreshVendorInvalidGrant(rf2)` receives HTTP 400 `invalid_grant` (`OAuthUnpaired`).
  4. `RefreshMarkFailed(rf2)` transitions `grantStatus` to `"refresh_failed"`, tombstones `t2`, and leaves `tokenGen = 2`.
  5. `RefreshStoreTokens(rf1)` runs `record_tokens(expected_token_generation=2)`: `tokenGen == 2` and `"refresh_failed" != "disconnected"`, so CAS **succeeds**, setting `grantStatus = "connected"`, `tokenGen = 3` (`resurrectedRefreshFail = TRUE`).

## Bounds, Assumptions & Non-Goals

- **Bounds:** `Polls = {"p1", "p2", "p3"}`, `Refreshes = {"rf1", "rf2"}`, `POLL_INTERVAL = 1`, `MAX_TIME = 4`, `MAX_GEN = 8`.
- **Assumptions:** SQLite write transactions serialize `begin_connect`, `_claim_poll`, `record_tokens`, `mark_refresh_failed`, `disconnect`, and `end_unauthorized_oauth_flows`; vendor HTTP calls execute outside database transactions.
- **Non-goals:** Encrypted secret-slot AES/Fernet cryptography, `DeviceSlowDown` interval backoff arithmetic, and `VaultOAuthService.disconnect` pre-commit `revoke_token_required` HTTP error handling are not modeled here.

## Expiry boundary

The flow deadline is modeled at MAX_TIME. ClaimPoll admits vendor calls only before that deadline. ExpireFlow ends a pending generation only when no lease is live. Python rechecks lease liveness inside the disconnect write transaction, including after a backward clock adjustment.


## Bound coverage and sensitivity checks

The clock horizon is four ticks and the lease lasts two ticks. The three-poll
sequence can claim at ticks 0, 2 and 3 when the second caller releases its
lease. A poll at tick 3 holds its lease through tick 5, so it remains live at
the flow deadline (tick 4).

The reachability probe deliberately asserts that all three callers cannot
have claimed in a flow where a lease lapsed. TLC must refute that assertion;
three clean releases do not satisfy the witness. With MAX_TIME reduced to
3, a reclaim cannot precede tick 2 and a third claim cannot precede tick 3,
which the strict deadline excludes. The probe must then survive and fail CI. The expiry mutant removes the
live-lease fence and must violate ApprovedFlowNotKilledByConcurrentPoll.
Both checks run in formal-tla, so shrinking the bounds enough to hide either
scenario causes verification to fail. The prior main-model state count is recorded above; the tightened probe result awaits CI.
