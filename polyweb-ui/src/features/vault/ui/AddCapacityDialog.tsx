import { useCallback, useState } from "react"
import type { FormEvent } from "react"
import { credentialAuthModes, providerIdentity, providerTypeName } from "@/domains/providers"
import type { KeyPool, VaultKey, VaultProject } from "@/domains/vault"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { FormActions } from "@/shared/ui/FormActions"
import { Modal } from "@/shared/ui/Modal"
import { ProviderDialogTitle } from "@/shared/ui/ProviderDialogTitle"
import { Select } from "@/shared/ui/select"
import { BalanceOption } from "./BalanceOption"
import { createCapacityKeys, initialAuthMode, keyStepRules } from "./capacityKeys"
import { KeyFormFields } from "./KeyFormFields"
import { keySaveError } from "./keySaveError"
import { PoolCapacityDialog } from "./PoolCapacityDialog"
import { VaultOAuthDialog } from "./VaultOAuthDialog"

function keyStepCopy(provider: string, projects: readonly VaultProject[]): string {
  const target = projects.length === 1 ? ` for ${projects[0]?.name}` : " for a project"
  return `You have no ${providerTypeName(provider)} key yet. Add one, then create the pool${target}`
}

export function AddCapacityDialog({ item, provider, pool, projects, project, onClose, onSaved }: {
  item?: VaultKey
  provider?: string
  pool?: KeyPool
  projects: readonly VaultProject[]
  project?: VaultProject
  onClose: () => void
  onSaved: () => void
}) {
  const [key, setKey] = useState(item)
  // The API key waiting for the optional balance connection to finish or be skipped.
  const [pendingKey, setPendingKey] = useState<VaultKey>()
  const [balanceKey, setBalanceKey] = useState<VaultKey>()
  const [label, setLabel] = useState(() => `${providerTypeName(provider ?? "")} key`)
  const [auth, setAuth] = useState(() => initialAuthMode(provider))
  const [connectBalance, setConnectBalance] = useState(true)
  const [secret, setSecret] = useState("")
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [submitted, setSubmitted] = useState(false)
  // Connected or skipped, the pool always uses the API key; the OAuth key only reads the balance.
  const continueToPool = useCallback(() => {
    setKey(pendingKey)
    setBalanceKey(undefined)
  }, [pendingKey])
  if (key) return <PoolCapacityDialog item={key} pool={pool} projects={projects} project={project} onClose={onClose} onSaved={onSaved} />
  if (!provider) return null
  if (balanceKey && pendingKey) return <VaultOAuthDialog keyId={balanceKey.id} onClose={continueToPool} onConnected={continueToPool} />
  const { balanceOAuth, offerKeyChoice, secretRequired, authMode } = keyStepRules(provider, auth)
  const withBalance = balanceOAuth && connectBalance
  async function addKey(event: FormEvent) {
    event.preventDefault()
    setSubmitted(true)
    if (!provider || !label.trim() || (secretRequired && !secret.trim())) return
    setPending(true)
    setError(null)
    try {
      const { created, balance } = await createCapacityKeys({ provider, label: label.trim(),
        authMode, secret: secretRequired ? secret : null }, withBalance)
      if (balance) {
        setPendingKey(created)
        setBalanceKey(balance)
      } else setKey(created)
    } catch (err) {
      setError(keySaveError("add", err))
      setSubmitted(false)
      setPending(false)
    } finally {
      setSecret("")
    }
  }
  return <Modal isOpen onClose={onClose} title={<ProviderDialogTitle providerId={providerIdentity(provider).id} title={`Add ${providerTypeName(provider)} key`} />} maxWidth="lg">
    <form onSubmit={(event) => void addKey(event)} className="space-y-4">
      <p>{keyStepCopy(provider, projects)}</p>
      <KeyFormFields idPrefix="capacity-key" label={label} setLabel={setLabel} secret={secret} setSecret={setSecret}
        submitted={submitted} showSecret={secretRequired}>
        {offerKeyChoice && (
          <Field id="capacity-auth" label="Authentication">
            <Select id="capacity-auth" value={auth} onValueChange={setAuth}
              options={credentialAuthModes(provider)} />
          </Field>
        )}
      </KeyFormFields>
      {balanceOAuth && <BalanceOption provider={provider} checked={connectBalance} onChange={setConnectBalance} />}
      {error && <p role="alert" className="fs-field-error">{error}</p>}
      <FormActions><Button type="button" variant="outline" size="form" onClick={onClose}>Cancel</Button>
        <Button type="submit" size="form" pending={pending}>{withBalance ? "Add key and connect" : "Add key"}</Button></FormActions>
    </form>
  </Modal>
}
