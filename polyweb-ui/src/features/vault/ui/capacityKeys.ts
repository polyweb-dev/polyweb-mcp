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

/** Create the call key and, when asked, the balance-only OAuth key that sits next to it. */
export async function createCapacityKeys(key: NewKey, withBalance: boolean): Promise<{ created: VaultKey; balance?: VaultKey }> {
  const created = await createVaultKey({ provider_type: key.provider, label: key.label, auth_mode: key.authMode,
    ...(key.secret === null ? {} : { secret: key.secret }), overcommit: true, contention_mode: "equal" })
  if (!withBalance) return { created }
  return { created, balance: await createBalanceKey(key.provider, key.label) }
}

/** Create the balance-only OAuth key next to an API key; ``undefined`` when it cannot be saved. */
export async function createBalanceKey(provider: string, label: string): Promise<VaultKey | undefined> {
  try {
    return await createVaultKey({ provider_type: provider, label: `${label} balance`,
      auth_mode: "oauth", overcommit: true, contention_mode: "equal" })
  } catch {
    // The API key is saved, so a failed balance key never blocks the next step.
    return undefined
  }
}
