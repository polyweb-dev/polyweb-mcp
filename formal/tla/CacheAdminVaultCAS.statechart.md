# CacheAdminVaultCAS Statechart

Models atomic system cache settings + encrypted vault secret writes inside `SettingsService.update_system_settings`'s single `BEGIN IMMEDIATE` transaction, revision-scoped immutable vault slots (`cache.<service>.r<vault_revision>`), and same-origin probe secret scoping.

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> read: ActorRead(a, targetUrl, mode) [SYSTEM_SETTINGS_READ]
    read --> denied: ActorCommitAtomic(readonly) [SYSTEM_SETTINGS_WRITE fails -> 403, 0 vault writes]
    read --> conflict: ActorCommitAtomic(admin) [expected_revision != settingsRev -> 409, 0 vault writes]
    read --> done: ActorCommitAtomic(admin) [rotate / clear / noop_meta atomically inside BEGIN IMMEDIATE]
    state "Runtime Reader (split two-step)" as reader {
        [*] --> r_idle
        r_idle --> r_loaded: ReaderReadSettings [snapshot settingsUrl & settingsVaultRev]
        r_loaded --> r_idle: ReaderFetchSlot [fetch immutable vaultSlots[readerVaultRev] across concurrent rotations/clears]
    }
```

## Invariants Verified by TLC

1. **`NoVaultDesyncOnCASConflict`**: Active `settingsVaultRev` always resolves to the key matching `settingsUrl` (or `"none"` after `clear_*_api_key=True`) and is never tombstoned or corrupted by a 409 conflict.
2. **`NoUnauthorizedVaultMutation`**: Read-only principals (`SYSTEM_SETTINGS_READ`) never mutate any vault slot before failing `SYSTEM_SETTINGS_WRITE`.
3. **`NoCrossEndpointSecretMismatch`**: Neither split two-step runtime readers (fetching immutable revision-scoped slots across concurrent rotations and key clears) nor connection probes (same-origin checked) ever transmit endpoint A's secret to endpoint B.
