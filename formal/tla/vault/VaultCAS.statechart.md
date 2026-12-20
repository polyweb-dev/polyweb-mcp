# VaultCAS Statechart (Multi-Namespace Transactional Settings + Secret-Slot CAS)

Models single- and cross-namespace transactional settings and encrypted vault updates across `cache` (`cache.<slot>.r<N>`), `storage` (`storage.<slot>.r<N>` + `cache` vector sync), and `models` (`models.<slot>.r<N>` + `cache` legacy sync), with pre-encryption outside `BEGIN IMMEDIATE`, structural enforcement that `vault_revision` increments only when a vault slot hook runs in the same transaction, multi-namespace expected-revision CAS, a one-shot split two-step runtime reader, and universal same-origin probe checks.

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> denied: ReadOnlyAttempt(targets) [SYSTEM_SETTINGS_WRITE fails -> 403, 0 mutations]
    idle --> prepared: AdminReadAndPrepare(a, targets, url, mode) [snapshot revisions + pre-encrypt outside BEGIN IMMEDIATE]
    prepared --> conflict: AdminCommitAtomic(a) [any target ns expected_revision != live nsRev -> 409, 0 mutations]
    prepared --> aborted: AdminAbortBeforeCommit(a) [SecretSlotConflict or hook error -> BEGIN IMMEDIATE rollback]
    prepared --> done: AdminCommitAtomic(a) [atomic multi-ns CAS + pre-encrypted slots / tombstones; noop_meta preserves vaultRev]
    state "Runtime Reader (one-shot split two-step)" as reader {
        [*] --> r_idle
        r_idle --> r_loaded: ReaderReadSnapshot(ns) [snapshot ns, nsUrl[ns], nsVaultRev[ns]]
        r_loaded --> r_done: ReaderFetchSlot [resolve immutable vaultSlots[readerNs][readerVaultRev]]
    }
```

## Invariants Verified by TLC

1. **`NoVaultDesyncOnCASConflict`**: Across every namespace (`cache`, `storage`, `models`), `nsVaultRev[ns] <= nsRev[ns]`, the active slot resolves to `KeyOf(ns, nsUrl[ns])` when a secret is expected (or `"none"` after clear/origin change), and no uncommitted future slots (`r > nsVaultRev[ns]`) exist after a 409 conflict or rollback.
2. **`NoUnauthorizedVaultMutation`**: Read-only principals never commit or mutate any vault slot (`ReadOnlyAttempt` -> `denied`), and every vault mutation corresponds 1-to-1 with an authorized committed CAS transition.
3. **`NoCrossEndpointSecretMismatch`**: Neither the split two-step runtime reader (`r_loaded`) nor same-origin probes (universally quantified over all `(ns, u)` in every reachable state) ever pair endpoint A's secret (or another namespace's secret) with endpoint B.
4. **`NoSilentCrossNamespaceOverwrite`**: Both `VaultCAS` and `VaultCASMutant` compute `staleSibling` in `AdminCommitAtomic`, while only the faithful model verifies expected revisions on ALL target namespaces so a concurrent single-namespace edit is never silently overwritten without 409 Conflict (`staleCrossNsCommits = 0`).

## Paired Mutants

1. **`VaultCASMutant`** (`NoSilentCrossNamespaceOverwrite`): Weakens the CAS guard to check only `PrimaryNs(targets)` (keeping all-target revision bounds and omitting reader/abort/read-only actions to stay minimal), silently overwriting a concurrently modified `cache` sibling.
2. **`VaultCASUnpairedBumpMutant`** (`NoVaultDesyncOnCASConflict`): Allows a `noop_meta` write to increment `nsVaultRev` without running a vault slot hook, stranding active secrets on an unpopulated slot.
