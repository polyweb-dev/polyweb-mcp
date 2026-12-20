# VaultCAS Statechart (Multi-Namespace Transactional Settings + Secret-Slot CAS)

Models single- and cross-namespace transactional settings and encrypted vault updates across `cache` (`cache.<slot>.r<N>`), `storage` (`storage.<slot>.r<N>` + `cache` vector sync), and `models` (`models.<slot>.r<N>` + `cache` legacy sync), with pre-encryption outside `BEGIN IMMEDIATE`, structural enforcement that `vault_revision` increments only when a vault slot hook runs in the same transaction, multi-namespace expected-revision CAS, split two-step runtime readers, and same-origin connection probes.

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> prepared: ActorReadAndPrepare(a, targets, url, mode) [snapshot revisions + pre-encrypt outside BEGIN IMMEDIATE]
    prepared --> denied: ActorCommitAtomic(readonly) [SYSTEM_SETTINGS_WRITE fails -> 403, 0 mutations]
    prepared --> conflict: ActorCommitAtomic(admin) [any target ns expected_revision != live nsRev -> 409, 0 mutations]
    prepared --> aborted: ActorAbortBeforeCommit(admin) [SecretSlotConflict or hook error -> BEGIN IMMEDIATE rollback]
    prepared --> done: ActorCommitAtomic(admin) [atomic multi-ns CAS + pre-encrypted slots / tombstones; noop_meta preserves vaultRev]
    state "Runtime Reader (split two-step)" as reader {
        [*] --> r_idle
        r_idle --> r_loaded: ReaderReadSnapshot(ns) [snapshot ns, nsUrl[ns], nsVaultRev[ns]]
        r_loaded --> r_idle: ReaderFetchSlot [resolve immutable vaultSlots[readerNs][readerVaultRev]]
    }
    state "Connection Probe (same-origin)" as probe {
        [*] --> p_ready
        p_ready --> p_ready: ProbeEndpoint(ns, u) [send key only when u = nsUrl[ns]]
    }
```

## Invariants Verified by TLC

1. **`NoVaultDesyncOnCASConflict`**: Across every namespace (`cache`, `storage`, `models`), `nsVaultRev[ns] <= nsRev[ns]`, the active slot resolves to `KeyOf(ns, nsUrl[ns])` when a secret is expected (or `"none"` after clear/origin change), and no uncommitted future slots (`r > nsVaultRev[ns]`) exist after a 409 conflict or rollback.
2. **`NoUnauthorizedVaultMutation`**: Read-only principals never commit or mutate any vault slot, and every vault mutation corresponds 1-to-1 with an authorized committed CAS transition.
3. **`NoCrossEndpointSecretMismatch`**: Neither split runtime readers nor same-origin probes ever pair endpoint A's secret (or another namespace's secret) with endpoint B.
4. **`NoSilentCrossNamespaceOverwrite`**: Cross-namespace writes (`storage+cache`, `models+cache`) verify expected revisions on ALL target namespaces so a concurrent single-namespace edit is never silently overwritten without 409 Conflict.

## Paired Mutants

1. **`VaultCASMutant`** (`NoSilentCrossNamespaceOverwrite`): On cross-namespace writes, checks only the primary namespace's expected revision and silently overwrites a concurrently modified `cache` namespace.
2. **`VaultCASUnpairedBumpMutant`** (`NoVaultDesyncOnCASConflict`): Allows a `noop_meta` write to increment `nsVaultRev` without running a vault slot hook, stranding active secrets on an unpopulated slot.
