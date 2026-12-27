import { useState } from "react"
import type { FormEvent } from "react"
import { authModeNeedsSecret, credentialAuthModes, credentialProviderTypes, providerIdentity, providerTypeName, supportsKeyless, supportsOAuth } from "@/domains/providers"
import { createVaultKey, rotateVaultKey, updateVaultKey } from "@/domains/vault"
import type { VaultKey } from "@/domains/vault"
import { AdvancedSection } from "@/shared/ui/AdvancedSection"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { FormActions } from "@/shared/ui/FormActions"
import { Modal } from "@/shared/ui/Modal"
import { ProviderDialogTitle } from "@/shared/ui/ProviderDialogTitle"
import { ProviderSelect } from "@/shared/ui/ProviderSelect"
import { Select } from "@/shared/ui/select"
import { NumericField } from "@/shared/ui/NumericField"
import { Switch } from "@/shared/ui/Switch"
import { BalanceNotSaved } from "./BalanceNotSaved"
import { BalanceOption } from "./BalanceOption"
import { createBalanceKey, initialAuthMode, keyStepRules } from "../model/capacityKeys"
import { useCatalogDisabledProviders } from "../model/useCatalogDisabledProviders"
import { KeyFormFields } from "./KeyFormFields"
import { keySaveError } from "./keySaveError"
import { SystemDisabledWarning } from "./SystemDisabledWarning"
import { VaultOAuthDialog } from "./VaultOAuthDialog"

type Mode = "add" | "settings" | "rotate"

function invalidCapacity(capacity: string): boolean {
  return capacity !== "" && (!Number.isInteger(Number(capacity)) || Number(capacity) <= 0)
}

function needsSecret(mode: Mode, auth: string): boolean {
  return mode === "rotate" || (mode === "add" && authModeNeedsSecret(auth))
}

function capacityToSave(form: HTMLFormElement, capacity: string, initial: string): string {
  return !form.elements.namedItem("key-limit") && invalidCapacity(capacity) ? initial : capacity
}

function invalidKeyValues({ mode, auth, label, capacity, secret }: {
  mode: Mode; auth: string; label: string; capacity: string; secret: string
}): boolean {
  return (mode !== "rotate" && (!label.trim() || invalidCapacity(capacity))) || (needsSecret(mode, auth) && !secret.trim())
}

function initialProvider(item?: VaultKey, preset?: string): string {
  // An empty preset (no provider chosen) falls back like a missing one.
  return item?.provider_type ?? (preset || undefined) ?? credentialProviderTypes()[0] ?? ""
}

function initialKeyValues(item?: VaultKey, preset?: string) {
  const provider = initialProvider(item, preset)
  return {
    provider,
    label: item?.label ?? `${providerTypeName(provider)} key`,
    overcommit: item?.overcommit ?? true,
    contention: item?.contention_mode ?? "equal",
  }
}

function initialKeyCapacity(item?: VaultKey) {
  return {
    capacity: item?.capacity?.limit?.toString() ?? "",
    windowSeconds: item?.capacity?.window_seconds ?? 60,
  }
}

/** A keyless-tier provider picks its authentication; Parallel's OAuth is only the balance option. */
function offersAuthChoice(mode: Mode, provider: string): boolean {
  return mode === "add" && !supportsOAuth(provider) && supportsKeyless(provider)
}

/** Whether a new key also offers the balance-only OAuth connection (Parallel). */
function offersBalance(mode: Mode, provider: string): boolean {
  return mode === "add" && supportsOAuth(provider)
}

const TITLES: Record<Mode, string> = { add: "Add key", rotate: "Rotate key", settings: "Edit key" }
const ACTIONS: Record<Mode, string> = { add: "Add key", rotate: "Rotate key", settings: "Save settings" }

function buildKeyPolicy({ label, capacity, windowSeconds, overcommit, contention }: {
  label: string
  capacity: string
  windowSeconds: number
  overcommit: boolean
  contention: "equal" | "ratio"
}) {
  return {
    label: label.trim(),
    capacity: capacity ? { limit: Number(capacity), window_seconds: windowSeconds } : null,
    overcommit,
    contention_mode: contention,
  }
}

async function submitKeyChange({ mode, item, provider, auth, secret, policy }: {
  mode: Mode
  item?: VaultKey
  provider: string
  auth: string
  secret: string
  policy: ReturnType<typeof buildKeyPolicy>
}) {
  if (mode === "add") {
    const keyless = !authModeNeedsSecret(auth)
    await createVaultKey({ ...policy, provider_type: provider, auth_mode: auth, ...(keyless ? {} : { secret }) })
    return
  }
  if (!item) return
  if (mode === "settings") await updateVaultKey(item.id, policy)
  else await rotateVaultKey(item.id, item.generation, secret)
}

function nextProviderSelection(value: string, current: { provider: string; label: string; auth: string }) {
  const provider = credentialProviderTypes().find((type) => providerIdentity(type).id === value) ?? value
  const label = current.label === `${providerTypeName(current.provider)} key` ? `${providerTypeName(provider)} key` : current.label
  // Rebase the selection onto a supported mode; when unsupported
  // modes overlap nothing, keep the previous choice untouched.
  const modes = credentialAuthModes(provider)
  const auth = modes.some((entry) => entry.value === current.auth) ? current.auth : (modes[0]?.value ?? current.auth)
  return { provider, label, auth }
}

function dialogTitle(mode: Mode, provider: string) {
  const title = TITLES[mode]
  return mode === "add" ? title : <ProviderDialogTitle providerId={providerIdentity(provider).id} title={title} />
}

function renderProviderField(mode: Mode, provider: string, onSelect: (value: string) => void) {
  if (mode !== "add") return null
  return (
    <Field id="vault-provider" label="Provider">
      <ProviderSelect id="vault-provider" value={providerIdentity(provider).id}
        options={credentialProviderTypes().map((type) => ({ value: providerIdentity(type).id, label: providerTypeName(type) }))}
        onValueChange={onSelect} />
    </Field>
  )
}

function renderDisabledWarning(mode: Mode, provider: string, disabledProviders: ReadonlySet<string>, canEditSystem: boolean) {
  if (mode !== "add" || !disabledProviders.has(provider)) return null
  return <SystemDisabledWarning provider={provider} canEditSystem={canEditSystem} />
}

function renderAdvancedFields({
  mode, capacity, setCapacity, windowSeconds, setWindowSeconds,
  overcommit, setOvercommit, contention, setContention, submitted,
}: {
  mode: Mode
  capacity: string
  setCapacity: (value: string) => void
  windowSeconds: number
  setWindowSeconds: (value: number) => void
  overcommit: boolean
  setOvercommit: (value: boolean) => void
  contention: "equal" | "ratio"
  setContention: (value: "equal" | "ratio") => void
  submitted: boolean
}) {
  if (mode === "rotate") return null
  return (
    <AdvancedSection label="Advanced">
      <NumericField id="key-limit" label="Key limit" min="1" value={capacity} onChange={setCapacity} error={submitted && invalidCapacity(capacity) ? "Enter a positive whole number" : undefined} hint="Enter the requests that the provider allows for this key, or leave empty if unknown" />
      <Field id="key-window" label="Rate unit">
        <Select id="key-window" value={String(windowSeconds)} onValueChange={(value) => setWindowSeconds(Number(value))}
          options={[{ value: "1", label: "Per second" }, { value: "60", label: "Per minute" }, { value: "3600", label: "Per hour" }]} />
      </Field>
      <Switch checked={overcommit} onChange={setOvercommit} label="Share spare capacity" description="Project limits can add up to more than the key limit. A busy project can use capacity other projects leave idle" />
      <Field id="key-contention" label="When projects compete">
        <Select id="key-contention" value={contention} onValueChange={(value) => setContention(value === "ratio" ? "ratio" : "equal")}
          options={[{ value: "equal", label: "Equal split" }, { value: "ratio", label: "By project limit" }]} />
      </Field>
    </AdvancedSection>
  )
}

export function KeyDialog({ mode, item, provider: preset, onClose, onSaved }: {
  mode: Mode
  item?: VaultKey
  /** Provider chosen before the dialog opened, such as from a provider row. */
  provider?: string
  onClose: () => void
  onSaved: () => void
}) {
  const initial = initialKeyValues(item, preset)
  const initialCapacity = initialKeyCapacity(item)
  const [provider, setProvider] = useState(initial.provider)
  const [label, setLabel] = useState(initial.label)
  const [auth, setAuth] = useState(() => initialAuthMode(initial.provider))
  const [secret, setSecret] = useState("")
  const [capacity, setCapacity] = useState(initialCapacity.capacity)
  const [windowSeconds, setWindowSeconds] = useState(initialCapacity.windowSeconds)
  const [overcommit, setOvercommit] = useState(initial.overcommit)
  const [contention, setContention] = useState<"equal" | "ratio">(initial.contention)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [submitted, setSubmitted] = useState(false)
  const [connectBalance, setConnectBalance] = useState(true)
  const [balanceKey, setBalanceKey] = useState<VaultKey>()
  const [balanceFailed, setBalanceFailed] = useState(false)
  const { disabledProviders, canEditSystem } = useCatalogDisabledProviders()
  const authMode = keyStepRules(provider, auth).authMode
  const withBalance = offersBalance(mode, provider) && connectBalance

  function selectProvider(value: string) {
    const next = nextProviderSelection(value, { provider, label, auth })
    setLabel(next.label)
    setProvider(next.provider)
    setAuth(next.auth)
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setSubmitted(true)
    const activeCapacity = capacityToSave(event.currentTarget, capacity, initialCapacity.capacity)
    if (invalidKeyValues({ mode, auth: authMode, label, capacity: activeCapacity, secret })) return
    const policy = buildKeyPolicy({ label, capacity: activeCapacity, windowSeconds, overcommit, contention })
    setPending(true)
    setError(null)
    try {
      await submitKeyChange({ mode, item, provider, auth: authMode, secret, policy })
      if (!withBalance) onSaved()
      else await createBalanceKey(provider, policy.label).then(setBalanceKey, () => setBalanceFailed(true))
    } catch (err) {
      setError(keySaveError(mode, err))
    } finally {
      setSecret("")
      setSubmitted(false)
      setPending(false)
    }
  }

  if (balanceKey) return <VaultOAuthDialog keyId={balanceKey.id} onClose={onSaved} onConnected={onSaved} />
  if (balanceFailed) return <BalanceNotSaved provider={provider} saved="The key is saved" onClose={onSaved} />
  return (
    <Modal isOpen onClose={onClose} title={dialogTitle(mode, provider)} maxWidth="lg">
      <form noValidate onSubmit={(event) => void save(event)} className="space-y-4">
        {mode === "rotate" && <p>Enter the new API key. Each project that uses this key switches to it at once</p>}
        {renderProviderField(mode, provider, selectProvider)}
        {renderDisabledWarning(mode, provider, disabledProviders, canEditSystem)}
        <KeyFormFields idPrefix="vault" label={label} setLabel={setLabel} secret={secret} setSecret={setSecret}
          submitted={submitted} showLabel={mode !== "rotate"} showSecret={needsSecret(mode, authMode)}>
          {offersAuthChoice(mode, provider) && (
            <Field id="vault-auth" label="Authentication">
              <Select id="vault-auth" value={auth} onValueChange={setAuth}
                options={credentialAuthModes(provider)} />
            </Field>
          )}
        </KeyFormFields>
        {offersBalance(mode, provider) && <BalanceOption provider={provider} checked={connectBalance} onChange={setConnectBalance} />}
        {renderAdvancedFields({
          mode, capacity, setCapacity, windowSeconds, setWindowSeconds,
          overcommit, setOvercommit, contention, setContention, submitted,
        })}
        {error && <p role="alert" className="fs-field-error">{error}</p>}
        <FormActions><Button type="button" variant="outline" size="form" onClick={onClose}>Cancel</Button><Button type="submit" size="form" pending={pending}>{withBalance ? "Add key and connect" : ACTIONS[mode]}</Button></FormActions>
      </form>
    </Modal>
  )
}
