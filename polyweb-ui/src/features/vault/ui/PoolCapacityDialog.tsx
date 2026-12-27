import { useState } from "react"
import type { FormEvent, ReactNode } from "react"
import { providerIdentity, providerTypeName, StopOperationConfirm, supportedOperationsOf, useFreeProvider } from "@/domains/providers"
import { assignKeyPool, createKeyPool, listKeyPools, poolDialogTitle, unassignKeyPool, updateKeyPool } from "@/domains/vault"
import type { KeyPool, KeyPoolInput, PoolOperation, VaultKey, VaultProject } from "@/domains/vault"
import { conflictDetail } from "@/shared/api/conflict"
import { AdvancedSection } from "@/shared/ui/AdvancedSection"
import { Button } from "@/shared/ui/button"
import { Checkbox } from "@/shared/ui/Checkbox"
import { Field } from "@/shared/ui/Field"
import { FormActions } from "@/shared/ui/FormActions"
import { Modal } from "@/shared/ui/Modal"
import { NumericField } from "@/shared/ui/NumericField"
import { ProviderDialogTitle } from "@/shared/ui/ProviderDialogTitle"
import { Select } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"
import { Switch } from "@/shared/ui/Switch"
import { capacitySubmitLabel } from "../model/capacityKeys"
import { useCatalogDisabledProviders } from "../model/useCatalogDisabledProviders"
import { PoolBudgetFields } from "./PoolBudgetFields"
import { projectPlaceholder } from "./projectPicker"
import { SystemDisabledWarning } from "./SystemDisabledWarning"

const operations: readonly PoolOperation[] = ["search", "fetch"]
const operationName = (operation: PoolOperation) => operation === "search" ? "Search" : "Fetch"

/** An edited pool keeps its own limit; a new pool starts from the key limit, else 60. */
function initialRateLimit(item: VaultKey, pool?: KeyPool): string {
  if (pool) return pool.rate.limit?.toString() ?? ""
  return item.capacity?.limit?.toString() ?? "60"
}

function initialPoolRate(item: VaultKey, pool?: KeyPool) {
  return {
    rate: initialRateLimit(item, pool),
    windowSeconds: pool?.rate.window_seconds ?? item.capacity?.window_seconds ?? 60,
  }
}

type OperationLimitValue = NonNullable<KeyPool["operation_limits"]>[PoolOperation]

/** The request count of one stored operation limit: a bare count or a windowed limit. */
function operationLimitText(limit: OperationLimitValue): string {
  return (typeof limit === "object" && limit !== null ? limit.rate_limit : limit)?.toString() ?? ""
}

function initialOperationRates(pool?: KeyPool) {
  const value = (operation: PoolOperation) => {
    const limit = pool?.operation_limits?.[operation]
    if (limit === undefined) return pool?.rate.limit?.toString() ?? (pool ? "" : "60")
    return operationLimitText(limit)
  }
  return {
    searchRate: value("search"),
    fetchRate: value("fetch"),
  }
}

function initialPoolBudget(pool?: KeyPool) {
  return {
    budget: pool?.budget?.limit.toString() ?? "",
    budgetEnabled: pool?.budget != null,
    period: pool?.budget?.period ?? "month",
    separate: pool?.operation_limits != null,
  }
}

function invalidBudget(enabled: boolean, budget: string): boolean {
  return enabled && (!budget || !Number.isFinite(Number(budget)) || Number(budget) < 0)
}

function operationLimit(prior: NonNullable<KeyPoolInput["operation_limits"]>[PoolOperation], limit: number | null, windowSeconds: number, poolWindow?: number) {
  if (typeof prior !== "object" || prior === null) return limit
  return { rate_limit: limit, rate_window_seconds: windowSeconds === poolWindow ? prior.rate_window_seconds : windowSeconds }
}

function hasSeparateWindows(pool: KeyPool | undefined): boolean {
  return Object.values(pool?.operation_limits ?? {}).some((value) => typeof value === "object" && value !== null)
}

function operationLimits(pool: KeyPool | undefined, selected: PoolOperation[], rates: Record<PoolOperation, string>, windowSeconds: number) {
  const limits: NonNullable<KeyPoolInput["operation_limits"]> = {}
  for (const operation of selected) {
    const value = rates[operation]
    const prior = pool?.operation_limits?.[operation]
    const limit = value === "" ? null : Number(value)
    if (pool?.operation_limits && prior === undefined && limit === pool.rate.limit) continue
    limits[operation] = operationLimit(prior, limit, windowSeconds, pool?.rate.window_seconds)
  }
  return limits
}

function initialPoolSelection(item: VaultKey, pool: KeyPool | undefined, eligible: readonly VaultProject[]) {
  return {
    projectId: eligible[0]?.id ?? "",
    label: pool?.label ?? "",
    selected: pool?.operations ?? supportedOperationsOf(item.provider_type),
  }
}

function poolName(label: string, project: VaultProject | undefined): string {
  return label || project?.name || ""
}

function renderPoolName(pool: KeyPool | undefined, name: string, setLabel: (value: string) => void) {
  return pool && <TextField id="pool-label" label="Name" type="text" value={name} onChange={setLabel} />
}

function eligibleProjects(projects: readonly VaultProject[], provider: string, fixedProject?: VaultProject) {
  return fixedProject ? [fixedProject] : projects.filter((project) => project.available_providers.includes(provider))
}

function poolProject(pool: KeyPool | undefined, projects: readonly VaultProject[], fixedProject?: VaultProject) {
  const name = fixedProject?.name ?? projects.find((entry) => entry.id === pool?.project_id)?.name ?? "—"
  return (pool || fixedProject) && <div><p className="fs-label">Project</p><p>{name}</p></div>
}

/** A new pool picks its project (unless fixed); the key is always shown. */
function renderProjectFields({ pool, fixedProject, eligible, projectId, keyLabel, keyFields, onProjectChange }: {
  pool?: KeyPool
  fixedProject?: VaultProject
  eligible: readonly VaultProject[]
  projectId: string
  keyLabel: string
  keyFields?: ReactNode
  onProjectChange: (value: string) => void
}) {
  return <>
    {!pool && !fixedProject && <Field id="pool-project" label="Project" hint="Only projects where you are the provider owner">
      <Select id="pool-project" value={projectId} onValueChange={onProjectChange}
        options={eligible.map((entry) => ({ value: entry.id, label: entry.name }))} placeholder={projectPlaceholder(eligible.length)} />
    </Field>}
    {keyFields ?? <div><p className="fs-label">Key</p><p>{keyLabel}</p></div>}
    {!pool && eligible.length === 0 && <p>You are not the provider owner of a project without this provider</p>}
  </>
}

function titleMode(pool: KeyPool | undefined, fixedProject?: VaultProject) {
  return pool ? "edit" : fixedProject ? "capacity" : "create"
}

function renderConfirmation({ confirm, item, projects, pool, selected, pending, close, save }: {
  confirm: PoolOperation | null
  item: VaultKey
  projects: readonly VaultProject[]
  pool?: KeyPool
  selected: PoolOperation[]
  pending: boolean
  close: () => void
  save: () => void
}) {
  if (!confirm) return null
  const remaining = selected.find((operation) => pool?.operations.includes(operation))
  return <StopOperationConfirm provider={item.provider_type} operation={confirm} remaining={remaining}
    projectName={projects.find((entry) => entry.id === pool?.project_id)?.name ?? "this project"}
    pending={pending} onClose={close} onConfirm={save} />
}

/** Submit label naming the outcome: save, turn the provider on, or share the key. */
function submitLabel(pool: KeyPool | undefined, fixedProject: VaultProject | undefined, provider: string): string {
  return pool ? "Save changes" : capacitySubmitLabel(provider, fixedProject, false)
}

function renderActions({ pool, pending, selected, projectId, label, onClose }: {
  pool?: KeyPool
  pending: boolean
  selected: PoolOperation[]
  projectId: string
  label: string
  onClose: () => void
}) {
  return <FormActions><Button type="button" variant="outline" size="form" onClick={onClose}>Cancel</Button><Button type="submit" size="form" pending={pending} disabled={selected.length === 0 || (!pool && !projectId)}>{label}</Button></FormActions>
}

function renderOperations(item: VaultKey, selected: PoolOperation[], setSelected: (value: PoolOperation[]) => void) {
  return <fieldset><legend className="fs-label">Allowed operations</legend>
    <div className="flex items-center gap-4">{operations.map((operation) => {
      const supported = supportedOperationsOf(item.provider_type).includes(operation)
      if (!supported) return <span key={operation} className="text-[var(--muted)]">{providerTypeName(item.provider_type)} has no {operationName(operation)}</span>
      return <Checkbox key={operation} label={operationName(operation)} checked={selected.includes(operation)} onChange={(checked) => setSelected(checked ? [...selected, operation] : selected.filter((entry) => entry !== operation))} />
    })}</div>
    {selected.length === 0 && <p role="alert" className="fs-field-error">Select at least one operation</p>}
  </fieldset>
}

function renderOperationRates({ separate, setSeparate, selected, searchRate, setSearchRate, fetchRate, setFetchRate }: {
  separate: boolean
  setSeparate: (value: boolean) => void
  selected: PoolOperation[]
  searchRate: string
  setSearchRate: (value: string) => void
  fetchRate: string
  setFetchRate: (value: string) => void
}) {
  return <div className="space-y-3">
    <Switch checked={separate} onChange={setSeparate} label="Limit Search and Fetch separately" />
    {separate && selected.includes("search") && <NumericField id="search-rate" label="Search requests" min="0" value={searchRate} onChange={setSearchRate} />}
    {separate && selected.includes("fetch") && <NumericField id="fetch-rate" label="Fetch requests" min="0" value={fetchRate} onChange={setFetchRate} />}
  </div>
}

const CONFLICT_TEXT: Readonly<Record<string, string>> = {
  POOL_NAME_TAKEN: "The limits did not save. Another project of this key already uses this name",
  PROJECT_HAS_PROVIDER_POOL: "This project already uses a key for this provider. Remove it from the project first",
  ALLOCATION_INFEASIBLE: "The limits did not save. The project limits add up to more than the key limit",
}

function poolSaveError(err: unknown): string {
  const conflict = conflictDetail(err)
  if (!conflict) return "The limits did not save. Try again"
  return CONFLICT_TEXT[conflict.code ?? ""] ?? "The limits did not save. They conflict with another project of this key"
}

function invalidRateValue(value: string): boolean {
  return value !== "" && (!Number.isInteger(Number(value)) || Number(value) < 0)
}

function activeRates(
  rate: string,
  separate: boolean,
  selected: PoolOperation[],
  rates: Record<PoolOperation, string>,
): string[] {
  return separate ? [rate, ...selected.map((op) => rates[op])] : [rate]
}

function hasInvalidPoolForm(form: {
  name: string
  hasBudget: boolean
  budget: string
  rate: string
  separate: boolean
  selected: PoolOperation[]
  rates: Record<PoolOperation, string>
}): boolean {
  const rateValues = activeRates(form.rate, form.separate, form.selected, form.rates)
  return !form.name.trim() || invalidBudget(form.hasBudget, form.budget) || rateValues.some(invalidRateValue)
}

type BudgetPeriod = "day" | "week" | "month"

function buildPoolInput(form: {
  name: string
  pool?: KeyPool
  projectId: string
  rate: string
  windowSeconds: number
  hasBudget: boolean
  budget: string
  period: BudgetPeriod
  selected: PoolOperation[]
  separate: boolean
  rates: Record<PoolOperation, string>
}): KeyPoolInput {
  return {
    label: form.name.trim(),
    ...(form.pool ? {} : { project_id: form.projectId }),
    rate: { limit: form.rate === "" ? null : Number(form.rate), window_seconds: form.windowSeconds },
    budget: !form.hasBudget || form.budget === "" ? null : { limit: Number(form.budget), period: form.period },
    operations: form.selected,
    operation_limits: form.separate ? operationLimits(form.pool, form.selected, form.rates, form.windowSeconds) : null,
  }
}

function removedAssignedOperation(pool: KeyPool | undefined, selected: PoolOperation[]): PoolOperation | undefined {
  return pool?.project_id ? pool.operations.find((op) => !selected.includes(op)) : undefined
}

/** Reuse an unassigned, unspent pool of this key with the same name (spend would count against the new budget). */
async function leftoverPool(keyId: string, payload: KeyPoolInput): Promise<KeyPool | undefined> {
  if (!payload.project_id) return undefined
  const pools = await listKeyPools(keyId)
  return pools.find((entry) => entry.project_id === null && entry.label === payload.label && entry.budget_used_usd === 0)
}

async function savePoolChange(itemId: string, pool: KeyPool | undefined, payload: KeyPoolInput, reuse: boolean) {
  if (pool) return updateKeyPool(pool.id, payload)
  const leftover = reuse ? await leftoverPool(itemId, payload) : undefined
  if (!leftover || !payload.project_id) return createKeyPool(itemId, payload)
  const { project_id: projectId, ...settings } = payload
  // Assigning is the step a project can refuse, so it runs first and leaves the settings untouched.
  await assignKeyPool(leftover.id, projectId)
  try {
    return await updateKeyPool(leftover.id, settings)
  } catch (err) {
    await unassignKeyPool(leftover.id).catch(() => undefined)
    throw err
  }
}

function renderRateAndBudgetControls({
  item, pool, free, hasBudget, setBudgetEnabled, budget, setBudget, period, setPeriod,
  rate, setRate, windowSeconds, setWindowSeconds, separate, setSeparate,
  selected, searchRate, setSearchRate, fetchRate, setFetchRate,
}: {
  item: VaultKey
  pool?: KeyPool
  free: boolean
  hasBudget: boolean
  setBudgetEnabled: (value: boolean) => void
  budget: string
  setBudget: (value: string) => void
  period: BudgetPeriod
  setPeriod: (value: BudgetPeriod) => void
  rate: string
  setRate: (value: string) => void
  windowSeconds: number
  setWindowSeconds: (value: number) => void
  separate: boolean
  setSeparate: (value: boolean) => void
  selected: PoolOperation[]
  searchRate: string
  setSearchRate: (value: string) => void
  fetchRate: string
  setFetchRate: (value: string) => void
}) {
  return <>
    <div className="grid grid-cols-2 gap-3">
      {!separate && <NumericField id="pool-rate" label="Request rate" min="0" value={rate} onChange={setRate} />}
      <Field id="pool-window" label="Rate unit"><Select id="pool-window" value={String(windowSeconds)} onValueChange={(value) => setWindowSeconds(Number(value))}
        options={[{ value: "1", label: "Per second" }, { value: "60", label: "Per minute" }, { value: "3600", label: "Per hour" }]} /></Field>
    </div>
    {separate && hasSeparateWindows(pool) &&
      <p className="fs-hint">Existing operation limits can have different rate units. Changing the rate unit sets both</p>}
    {/* One disclosure holds every optional limit; it opens by itself when one is in use. */}
    <AdvancedSection label="Customize limits" initialOpen={separate || hasBudget}>
      {supportedOperationsOf(item.provider_type).length > 1 && renderOperationRates({ separate, setSeparate, selected, searchRate, setSearchRate, fetchRate, setFetchRate })}
      {!free && <PoolBudgetFields enabled={hasBudget} setEnabled={setBudgetEnabled} budget={budget} setBudget={setBudget} period={period} setPeriod={setPeriod} pool={pool} />}
    </AdvancedSection>
  </>
}

/** Key fields shown in place of the key line; ``save`` resolves the key (null if invalid) before the pool saves. */
export interface NewPoolKey {
  fields: ReactNode
  submitLabel: string
  isNew: boolean
  save: () => Promise<VaultKey | null>
}

export function PoolCapacityDialog({ item, pool, projects, project: fixedProject, newKey, onClose, onSaved }: {
  item: VaultKey
  pool?: KeyPool
  projects: readonly VaultProject[]
  project?: VaultProject
  newKey?: NewPoolKey
  onClose: () => void
  onSaved: (key: VaultKey) => void | Promise<void>
}) {
  const free = useFreeProvider(item.provider_type)
  const eligible = eligibleProjects(projects, item.provider_type, fixedProject)
  const initialRate = initialPoolRate(item, pool)
  const initialOperations = initialOperationRates(pool)
  const initialBudget = initialPoolBudget(pool)
  const initialSelection = initialPoolSelection(item, pool, eligible)
  const [projectId, setProjectId] = useState(initialSelection.projectId)
  const [label, setLabel] = useState(initialSelection.label)
  const [selected, setSelected] = useState<PoolOperation[]>(initialSelection.selected)
  const [rate, setRate] = useState(initialRate.rate)
  const [windowSeconds, setWindowSeconds] = useState(initialRate.windowSeconds)
  const [budget, setBudget] = useState(initialBudget.budget)
  const [budgetEnabled, setBudgetEnabled] = useState(initialBudget.budgetEnabled)
  const hasBudget = budgetEnabled && !free
  const [period, setPeriod] = useState(initialBudget.period)
  const [separate, setSeparate] = useState(initialBudget.separate)
  const [searchRate, setSearchRate] = useState(initialOperations.searchRate)
  const [fetchRate, setFetchRate] = useState(initialOperations.fetchRate)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [confirm, setConfirm] = useState<PoolOperation | null>(null)
  const { disabledProviders, canEditSystem } = useCatalogDisabledProviders()
  const project = eligible.find((entry) => entry.id === projectId)
  const name = poolName(label, project)
  const operationRates: Record<PoolOperation, string> = { search: searchRate, fetch: fetchRate }

  async function saveKeyAndPool(): Promise<VaultKey | null> {
    const payload = buildPoolInput({ name, pool, projectId, rate, windowSeconds, hasBudget, budget, period, selected, separate, rates: operationRates })
    const key = newKey ? await newKey.save() : item
    if (key) await savePoolChange(key.id, pool, payload, !newKey?.isNew)
    return key
  }

  async function save() {
    setPending(true)
    setError(null)
    const key = await saveKeyAndPool().catch((err: unknown) => {
      setError(poolSaveError(err))
      return null
    })
    if (key) await onSaved(key)
    setPending(false)
    setConfirm(null)
  }

  function submit(event: FormEvent) {
    event.preventDefault()
    if (hasInvalidPoolForm({ name, hasBudget, budget, rate, separate, selected, rates: operationRates })) {
      setError("Enter a name and valid limits")
      return
    }
    const removed = removedAssignedOperation(pool, selected)
    if (removed) setConfirm(removed)
    else void save()
  }

  return (
    <>
      <Modal isOpen onClose={onClose} title={<ProviderDialogTitle providerId={providerIdentity(item.provider_type).id} title={poolDialogTitle(titleMode(pool, fixedProject), providerTypeName(item.provider_type))} />} maxWidth="lg">
        <form onSubmit={submit} className="space-y-4">
          {!pool && disabledProviders.has(item.provider_type) && (
            <SystemDisabledWarning provider={item.provider_type} canEditSystem={canEditSystem} />
          )}
          {poolProject(pool, projects, fixedProject)}
          {renderProjectFields({ pool, fixedProject, eligible, projectId, keyLabel: item.label, keyFields: newKey?.fields,
            onProjectChange: (value) => { setProjectId(value); setLabel("") } })}
          {renderPoolName(pool, name, setLabel)}
          {renderOperations(item, selected, setSelected)}
          {renderRateAndBudgetControls({
            item, pool, free, hasBudget, setBudgetEnabled, budget, setBudget, period, setPeriod,
            rate, setRate, windowSeconds, setWindowSeconds, separate, setSeparate,
            selected, searchRate, setSearchRate, fetchRate, setFetchRate,
          })}
          {error && <p role="alert" className="fs-field-error">{error}</p>}
          {renderActions({ pool, pending, selected, projectId, label: newKey?.submitLabel ?? submitLabel(pool, fixedProject, item.provider_type), onClose })}
        </form>
      </Modal>
      {renderConfirmation({ confirm, item, projects, pool, selected, pending, close: () => setConfirm(null), save: () => void save() })}
    </>
  )
}
