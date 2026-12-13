import { authModeNeedsSecret, credentialAuthModes, supportsKeyless, supportsOAuth } from "@/domains/providers"
import { createVaultKey } from "@/domains/vault"
import type { VaultKey } from "@/domains/vault"

/** What the inline key step asks for one provider and auth selection. */
export interface KeyStepRules {
  /** Parallel: the pool key is an API key, and OAuth is an optional balance-only connection. */
  balanceOAuth: boolean
  offerKeyChoice: boolean
  secretRequired: boolean
  authMode: string
}

export function initialAuthMode(provider: string | undefined): string {
  return credentialAuthModes(provider ?? "")[0]?.value ?? "api_key"
}

export function keyStepRules(provider: string, auth: string): KeyStepRules {
  // Parallel's OAuth grant only reads the account balance, so calls always need an API key.
  const balanceOAuth = supportsOAuth(provider)
  return {
    balanceOAuth,
    offerKeyChoice: supportsKeyless(provider) && !balanceOAuth,
    secretRequired: balanceOAuth || authModeNeedsSecret(auth),
    authMode: balanceOAuth ? "api_key" : auth,
  }
}

export interface NewKey { provider: string; label: string; authMode: string; secret: string | null }

/** Create the key that backs the pool. */
export async function createCapacityKey(key: NewKey): Promise<VaultKey> {
  return createVaultKey({ provider_type: key.provider, label: key.label, auth_mode: key.authMode,
    ...(key.secret === null ? {} : { secret: key.secret }), overcommit: true, contention_mode: "equal" })
}

/** The key a new pool will use, before it is saved: it drives the pool form's defaults. */
export function draftKey(provider: string, label: string, authMode: string): VaultKey {
  return { id: "", provider_type: provider, label, auth_mode: authMode, status: "active", generation: 0,
    created_at: "", capacity: null, overcommit: true, contention_mode: "equal", pool_count: 0 }
}

const BALANCE_SUFFIX = " balance"
const LABEL_MAX_LENGTH = 100

/** The balance key's label: the API key's label plus " balance", cut to fit the 100-character limit. */
export function balanceLabel(label: string): string {
  return `${label.slice(0, LABEL_MAX_LENGTH - BALANCE_SUFFIX.length)}${BALANCE_SUFFIX}`
}

/** Create the balance-only OAuth key next to an API key; rejects when it cannot be saved. */
export function createBalanceKey(provider: string, label: string): Promise<VaultKey> {
  return createVaultKey({ provider_type: provider, label: balanceLabel(label),
    auth_mode: "oauth", overcommit: true, contention_mode: "equal" })
}

/** Create the balance-only OAuth key for an API key that has none yet; rejects when it cannot be saved. */
export function createBalanceKeyFor(key: VaultKey): Promise<VaultKey> {
  return createBalanceKey(key.provider_type, key.label)
}
