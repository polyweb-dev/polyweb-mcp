import { useState } from "react"
import { credentialAuthModes, providerTypeName } from "@/domains/providers"
import type { VaultKey, VaultProject } from "@/domains/vault"
import { Field } from "@/shared/ui/Field"
import { Select } from "@/shared/ui/select"
import { BalanceNotSaved } from "./BalanceNotSaved"
import { BalanceOption } from "./BalanceOption"
import { createBalanceKey, createCapacityKey, draftKey, initialAuthMode, keyStepRules } from "../model/capacityKeys"
import { KeyFormFields } from "./KeyFormFields"
import { keySaveError } from "./keySaveError"
import { PoolCapacityDialog } from "./PoolCapacityDialog"
import { VaultOAuthDialog } from "./VaultOAuthDialog"

/**
 * The pool form for a provider with no key yet: it also takes the new key (and, for Parallel, the
 * optional balance connection), so the key, the limits and the budget are saved with one button.
 */
export function NewKeyCapacityDialog({ provider, projects, project, onClose, onSaved }: {
  provider: string
  projects: readonly VaultProject[]
  project?: VaultProject
  onClose: () => void
  onSaved: () => void
}) {
  const [label, setLabel] = useState(() => `${providerTypeName(provider)} key`)
  const [auth, setAuth] = useState(() => initialAuthMode(provider))
  const [connectBalance, setConnectBalance] = useState(true)
  const [secret, setSecret] = useState("")
  const [submitted, setSubmitted] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [balanceKey, setBalanceKey] = useState<VaultKey>()
  const [balanceFailed, setBalanceFailed] = useState(false)
  // Kept across retries, so a pool that fails to save never creates the key twice.
  const [created, setCreated] = useState<VaultKey>()
  if (balanceKey) return <VaultOAuthDialog keyId={balanceKey.id} onClose={onSaved} onConnected={onSaved} />
  if (balanceFailed) return <BalanceNotSaved provider={provider} saved="The pool" onClose={onSaved} />
  const { balanceOAuth, offerKeyChoice, secretRequired, authMode } = keyStepRules(provider, auth)
  const withBalance = balanceOAuth && connectBalance

  async function saveKey(): Promise<VaultKey | null> {
    if (created) return created
    setSubmitted(true)
    if (!label.trim() || (secretRequired && !secret.trim())) return null
    setError(null)
    try {
      const key = await createCapacityKey({ provider: provider, label: label.trim(), authMode,
        secret: secretRequired ? secret : null })
      setCreated(key)
      setSecret("")
      return key
    } catch (err) {
      setError(keySaveError("add", err))
      setSecret("")
      setSubmitted(false)
      return null
    }
  }
  // The pool always runs on the API key; the OAuth key only reads the balance. Its label follows the
  // saved key, so an edit after the key saved never mismatches the two.
  async function poolSaved(key: VaultKey) {
    if (!withBalance) return onSaved()
    try {
      setBalanceKey(await createBalanceKey(provider, key.label))
    } catch {
      setBalanceFailed(true)
    }
  }

  const fields = <>
    <p>You have no {providerTypeName(provider)} key yet. Add it here with the pool</p>
    <KeyFormFields idPrefix="capacity-key" label={label} setLabel={setLabel} secret={secret} setSecret={setSecret}
      submitted={submitted} showSecret={secretRequired && !created}>
      {offerKeyChoice && (
        <Field id="capacity-auth" label="Authentication">
          <Select id="capacity-auth" value={auth} onValueChange={setAuth} options={credentialAuthModes(provider)} />
        </Field>
      )}
    </KeyFormFields>
    {balanceOAuth && <BalanceOption provider={provider} checked={connectBalance} onChange={setConnectBalance} />}
    {error && <p role="alert" className="fs-field-error">{error}</p>}
  </>
  return <PoolCapacityDialog item={draftKey(provider, label, authMode)} projects={projects} project={project}
    newKey={{ fields, isNew: true, save: saveKey, submitLabel: withBalance ? "Create pool and connect" : "Create pool" }}
    onClose={onClose} onSaved={poolSaved} />
}
