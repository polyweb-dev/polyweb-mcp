# CacheAdminVaultCAS Statechart

Models atomic system cache settings and encrypted vault secret updates inside `SettingsService.update_system_settings`'s single `BEGIN IMMEDIATE` transaction (with `before_commit` rollback semantics), immutable revision-scoped vault slots (`cache.<service>.r<vault_revision>`), clear-key and endpoint-origin-change (`change_url_no_key`) tombstoning, split two-step runtime readers, and same-origin connection probe secret scoping.

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> read: ActorRead(a, targetUrl, mode) [SYSTEM_SETTINGS_READ]
    read --> denied: ActorCommitAtomic(readonly) [SYSTEM_SETTINGS_WRITE fails -> 403, 0 mutations]
    read --> conflict: ActorCommitAtomic(admin) [expected_revision != settingsRev -> 409, 0 mutations]
    read --> aborted: ActorAbortBeforeCommit(admin) [before_commit raises -> BEGIN IMMEDIATE rollback]
    read --> done: ActorCommitAtomic(admin) [rotate / clear+tombstone / change_url_no_key+tombstone / noop_meta atomically]
    state "Runtime Reader (split two-step)" as reader {
        [*] --> r_idle
        r_idle --> r_loaded: ReaderReadSettings [snapshot settingsUrl and settingsVaultRev]
        r_loaded --> r_idle: ReaderFetchSlot [resolve immutable vaultSlots[readerVaultRev]]
    }
    state "Connection Probe (same-origin)" as probe {
        [*] --> p_ready
        p_ready --> p_ready: ProbeEndpoint(u) [send active key only when u = settingsUrl]
    }
```

## Invariants Verified by TLC

1. **`NoVaultDesyncOnCASConflict`**: Server-owned `settingsVaultRev <= settingsRev`, the active slot always resolves to `KeyOf(settingsUrl)` when a secret is configured (or `"none"` after `clear` or `change_url_no_key` tombstones old and new slots), and no uncommitted future vault slots (`r > settingsVaultRev`) exist after a 409 conflict or `before_commit` rollback.
2. **`NoUnauthorizedVaultMutation`**: Read-only principals (`SYSTEM_SETTINGS_READ`) never commit (`actorPhase["readonly"] != "done"`), every vault write corresponds 1-to-1 with an authorized committed CAS transition (`vaultMutationCount = committedVaultOps`), and no settings or vault state changes before an admin commits.
3. **`NoCrossEndpointSecretMismatch`**: Neither split two-step runtime readers (resolving immutable or tombstoned slots across concurrent rotations, clears, and origin changes) nor same-origin connection probes ever pair endpoint A's secret with endpoint B.

## Paired Mutant (`CacheAdminVaultCASMutant`)

Mutates the active vault slot directly in `ActorWriteVaultBeforeCAS` before checking `SYSTEM_SETTINGS_WRITE` authorization and `expected_revision` CAS, and also allows `change_url_no_key` to update `settingsUrl` without tombstoning the old origin's key, while preserving `TypeOK` and the exact same invariant formulas. The mutant violates all three safety invariants; `formal/tla/run-tlc.sh` stops on the first violated safety invariant found in BFS.
