import { useCallback, useContext, useEffect, useState } from "react"
import { useNavigate, useSearchParams } from "react-router"
import { Layers, Sparkles } from "lucide-react"
import { useAuth } from "@/domains/auth"
import { providerTypeName } from "@/domains/providers"
import { createBalanceKeyFor } from "../model/capacityKeys"
import { useCatalogDisabledProviders } from "../model/useCatalogDisabledProviders"
import { deleteKeyPool, deleteVaultKey, disconnectVaultOAuth, getVaultOAuth, keyServesCalls, listKeyPools, listVaultKeys, listVaultProjects, unassignKeyPool } from "@/domains/vault"
import type { KeyPool, VaultKeyDeleteResult, VaultProject } from "@/domains/vault"
import { ApiError } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { NotificationsContext } from "@/shared/notifications/context"
import { Button } from "@/shared/ui/button"
import { ConfirmDialog } from "@/shared/ui/ConfirmDialog"
import { EmptyState } from "@/shared/ui/EmptyState"
import { RowActionsMenu } from "@/shared/ui/RowActionsMenu"
import { PageHeader } from "@/shared/ui/PageHeader"
import { AddCapacityDialog } from "./AddCapacityDialog"
import { BulkPoolsDialog } from "./BulkPoolsDialog"
import { foldBalanceRows } from "../model/balanceRows"
import { KeyDialog } from "./KeyDialog"
import { KeylessDefaultsDialog } from "./KeylessDefaultsDialog"
import { KeysTable } from "./KeysTable"
import { PoolProjectDialog } from "./PoolProjectDialog"
import { ProvidersWithoutKeys } from "./ProvidersWithoutKeys"
import { TeamMappingDialog } from "./TeamMappingDialog"
import { VaultOAuthDialog } from "./VaultOAuthDialog"
import { resolveVaultProjectName } from "./vaultTableTypes"
import type { KeyAction, PoolAction, VaultRow } from "./vaultTableTypes"
import { LoadingRows } from "@/shared/ui/LoadingRows"

type Dialog =
  | { type: "add"; provider?: string }
  | { type: "bulk" }
  | { type: "keyless-defaults"; projectId?: string }
  | { type: Exclude<KeyAction, "balance">; row: VaultRow }
  | { type: PoolAction; row: VaultRow; pool: KeyPool }

async function loadVault(signal: AbortSignal): Promise<{ rows: VaultRow[]; projects: VaultProject[] }> {
  const [keys, projects] = await Promise.all([listVaultKeys(signal), listVaultProjects(signal)])
  const rows = await Promise.all(keys.map(async (key) => {
    const [pools, oauth] = await Promise.all([
      listKeyPools(key.id, signal),
      key.auth_mode === "oauth" ? getVaultOAuth(key.id, signal).then((value) => value.status).catch(() => null) : Promise.resolve(null),
    ])
    return { key, pools, oauth }
  }))
  return { rows: foldBalanceRows(rows), projects }
}

/** The failed-load view: not deployed yet (404), or a retryable failure. */
function loadErrorView(error: unknown, onRetry: () => void) {
  return error instanceof ApiError && error.status === 404
    ? <EmptyState title="Provider keys are not available yet" description="Try again later" />
    : <div><p role="alert">The keys did not load. Try again.</p><Button size="form" variant="outline" onClick={onRetry}>Retry</Button></div>
}

type VaultResource = ReturnType<typeof useScopedResource<{ rows: VaultRow[]; projects: VaultProject[] }>>

function vaultScopeKey(account: { id: string } | null | undefined): string {
  return `vault:${account?.id ?? ""}`
}

function readyVaultData(resource: VaultResource): { rows: VaultRow[]; projects: VaultProject[] } {
  return resource.status === "ready" ? resource.data : { rows: [], projects: [] }
}

function resolveToastMessage(dialog: Dialog | null, notice?: unknown): string | null {
  // A click handler wired straight to onSaved passes its event; only text is a notice.
  if (typeof notice === "string") return notice
  return dialog ? successMessage(dialog) : null
}

/** Whether a row is a Parallel balance connection rather than a key that serves calls. */
function isBalanceKey(row: VaultRow): boolean {
  return !keyServesCalls(row.key)
}

async function runConfirmAction(
  dialog: Extract<Dialog, { row: VaultRow }>,
  projects: VaultProject[],
  onBalanceDeleted: () => void,
): Promise<string | undefined> {
  if ("pool" in dialog) {
    if (dialog.type === "delete") await deleteKeyPool(dialog.pool.id)
    else if (dialog.type === "unassign") await unassignKeyPool(dialog.pool.id)
    return undefined
  }
  if (dialog.type === "delete") {
    // The balance connection goes first: its revocation at the provider is the step that can
    // fail, and the API key must still exist for the owner to retry.
    if (dialog.row.balance) {
      await deleteVaultKey(dialog.row.balance.key.id)
      onBalanceDeleted()
    }
    const result = await deleteVaultKey(dialog.row.key.id)
    return deletedKeyMessage(result, projects)
  }
  if (dialog.type === "disconnect") await disconnectVaultOAuth(dialog.row.key.id)
  return undefined
}

function renderVaultContent({ resource, projects, canManageTeams, disabledProviders, onAdd, onKey, onPool }: {
  resource: VaultResource
  projects: VaultProject[]
  canManageTeams: boolean
  disabledProviders: ReadonlySet<string>
  onAdd: (provider: string) => void
  onKey: (type: KeyAction, row: VaultRow) => void
  onPool: (type: PoolAction, row: VaultRow, pool: KeyPool) => void
}) {
  if (resource.status === "loading") return <LoadingRows label="Loading keys…" rows={4} />
  if (resource.status === "error") return loadErrorView(resource.error, () => void resource.reload())
  const { rows } = resource.data
  return <div className="space-y-8">
    {rows.length > 0 && <KeysTable rows={rows} projects={projects} canManageTeams={canManageTeams} disabledProviders={disabledProviders} onKey={onKey} onPool={onPool} />}
    <ProvidersWithoutKeys rows={rows} disabledProviders={disabledProviders} onAdd={onAdd} />
  </div>
}

/**
 * `?add=1` (from Find or another page) opens the add dialog once;
 * `?free=<project>` (from a new project) opens the free-providers dialog for it.
 */
function useAddRequest(open: (dialog: Dialog) => void, ready: boolean) {
  const [params, setParams] = useSearchParams()
  const requested = params.get("add") === "1"
  const freeFor = params.get("free")
  useEffect(() => {
    // Wait for the keys to load, so a load error shows its Retry view instead of a dialog.
    if (!ready || (!requested && !freeFor)) return
    open(freeFor ? { type: "keyless-defaults", projectId: freeFor } : { type: "add" })
    setParams((previous) => {
      const next = new URLSearchParams(previous)
      next.delete("add")
      next.delete("free")
      return next
    }, { replace: true })
  }, [ready, requested, freeFor, open, setParams])
}

/**
 * Where a `?free=` setup for a new project returns: that project, but only
 * after a clean run (a partial one is fixed from the key rows here) and only
 * for a project the caller has, by its real id from the dialog.
 */
function freeSetupReturnPath(
  dialog: Dialog | null,
  result: { projectId?: string; complete: boolean } | undefined,
  projects: readonly { id: string }[],
): string | null {
  if (dialog?.type !== "keyless-defaults" || dialog.projectId === undefined || result?.complete !== true) return null
  const target = result.projectId
  return projects.some((project) => project.id === target) && target !== undefined ? `/p/${encodeURIComponent(target)}` : null
}

/** Rarely used bulk actions sit in one overflow menu beside the primary action. */
function headerActions(open: (dialog: Dialog) => void) {
  return <>
    <RowActionsMenu label="More actions" actions={[
      { key: "keyless", label: "Free providers for a project", icon: Sparkles, onSelect: () => open({ type: "keyless-defaults" }) },
      { key: "bulk", label: "Share keys with a project", icon: Layers, onSelect: () => open({ type: "bulk" }) },
    ]} />
    <Button size="form" onClick={() => open({ type: "add" })}>Add key</Button>
  </>
}

export function KeysPoolsPage({ canManageTeams = false }: { canManageTeams?: boolean } = {}) {
  const { account } = useAuth()
  const navigate = useNavigate()
  const { disabledProviders } = useCatalogDisabledProviders()
  const resource = useScopedResource({ scopeKey: vaultScopeKey(account), load: loadVault })
  const [dialog, setDialog] = useState<Dialog | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const notifications = useContext(NotificationsContext)
  const reload = resource.reload
  const close = () => { setDialog(null); setError(null) }
  const closeConnect = () => { close(); void reload() }
  const [creatingBalance, setCreatingBalance] = useState(false)
  const { rows, projects } = readyVaultData(resource)
  const saved = (notice?: unknown, result?: { projectId?: string; complete: boolean }) => {
    const message = resolveToastMessage(dialog, notice)
    if (message !== null) notifications?.showToast(message, result?.complete === false ? "warning" : "success")
    const back = freeSetupReturnPath(dialog, result, projects)
    if (back !== null) navigate(back)
    close()
    void reload()
  }
  const connected = useCallback(() => { void reload() }, [reload])
  // A key row without a balance connection gets its balance key first, then the connect flow.
  async function connectNewBalance(row: VaultRow) {
    if (creatingBalance) return
    setCreatingBalance(true)
    try {
      const key = await createBalanceKeyFor(row.key)
      setDialog({ type: "connect", row: { key, pools: [], oauth: null } })
    } catch {
      notifications?.showToast("The balance connection did not start. Try again", "error")
      void reload()
    } finally {
      setCreatingBalance(false)
    }
  }
  useAddRequest(setDialog, resource.status === "ready")
  async function confirm() {
    if (!dialog || !hasRow(dialog)) return
    setPending(true)
    setError(null)
    try {
      saved(await runConfirmAction(dialog, projects, () => {
        // A retry after a later failure must not delete the balance key again.
        setDialog({ ...dialog, row: { key: dialog.row.key, pools: dialog.row.pools, oauth: dialog.row.oauth } })
      }))
    } catch {
      setError("The change did not save. Try again")
      void reload()
    } finally {
      setPending(false)
    }
  }
  return (
    <section className="flex flex-1 flex-col">
      <PageHeader
        title="Provider keys"
        description="Your keys for each provider, and the projects that use them"
        actions={headerActions(setDialog)}
      />
      <div>
        {renderVaultContent({
          resource,
          projects,
          canManageTeams,
          disabledProviders,
          onAdd: (provider) => setDialog({ type: "add", provider }),
          onKey: (type, row) => {
            if (type === "balance") void connectNewBalance(row)
            else setDialog({ type, row })
          },
          onPool: (type, row, pool) => setDialog({ type, row, pool }),
        })}
      </div>
      {renderDialogs({ dialog, rows, projects, close, closeConnect, saved, connected, pending, error, confirm })}
    </section>
  )
}

/** Name the projects that lost the key, once each; never a raw id. */
function deletedKeyMessage(result: VaultKeyDeleteResult, projects: VaultProject[]): string {
  const ids = [...new Set(result.deleted_pools.flatMap(({ project_id }) => project_id ? [project_id] : []))]
  const names = [...new Set(ids.map((id) => resolveVaultProjectName(id, projects)))].sort((a, b) => a.localeCompare(b))
  if (names.length === 0) return "Key deleted"
  return `Key deleted. ${names.join(", ")} no longer ${names.length === 1 ? "uses" : "use"} it`
}

interface DialogProps {
  dialog: Dialog | null
  rows: VaultRow[]
  projects: VaultProject[]
  close: () => void
  closeConnect: () => void
  saved: (notice?: string) => void
  connected: () => void
  pending: boolean
  error: string | null
  confirm: () => Promise<void>
}

/** A settings or rotate dialog of one key (not of a pool). */
function isKeyEditDialog(dialog: Dialog): dialog is { type: "settings" | "rotate"; row: VaultRow } {
  return "row" in dialog && !("pool" in dialog) && (dialog.type === "settings" || dialog.type === "rotate")
}

/** A copy or assign dialog of one pool. */
function isPoolProjectDialog(dialog: Dialog | null): dialog is { type: "copy" | "assign"; row: VaultRow; pool: KeyPool } {
  return dialog !== null && "pool" in dialog && (dialog.type === "copy" || dialog.type === "assign")
}

/** A destructive key or pool action that runs through the confirmation dialog. */
function isConfirmDialog(dialog: Dialog | null): dialog is Extract<Dialog, { row: VaultRow }> & { type: "delete" | "unassign" | "disconnect" } {
  return dialog !== null && "row" in dialog && (dialog.type === "delete" || dialog.type === "unassign" || dialog.type === "disconnect")
}

function renderDialogs(props: DialogProps) {
  return <>
    {renderEditDialogs(props)}
    {renderActionDialogs(props)}
  </>
}

function renderKeyDialogs(dialog: Dialog, close: () => void, saved: (notice?: string) => void) {
  if (dialog.type === "add") return <KeyDialog mode="add" provider={dialog.provider} onClose={close} onSaved={() => saved()} />
  if (isKeyEditDialog(dialog)) return <KeyDialog mode={dialog.type} item={dialog.row.key} onClose={close} onSaved={() => saved()} />
  if (dialog.type === "team") return <TeamMappingDialog item={dialog.row.key} onClose={close} onSaved={saved} />
  return null
}

function renderEditDialogs({ dialog, rows, projects, close, saved }: DialogProps) {
  if (!dialog) return null
  return <>
    {renderKeyDialogs(dialog, close, saved)}
    {dialog.type === "bulk" && <BulkPoolsDialog rows={rows.filter((row) => keyServesCalls(row.key))} projects={projects} onClose={close} onSaved={saved} />}
    {dialog.type === "keyless-defaults" && <KeylessDefaultsDialog rows={rows} projects={projects} initialProjectId={dialog.projectId} onClose={close} onSaved={saved} />}
    {dialog.type === "create" && <AddCapacityDialog item={dialog.row.key} projects={projects} onClose={close} onSaved={() => saved()} />}
    {"pool" in dialog && dialog.type === "edit" && <AddCapacityDialog item={dialog.row.key} pool={dialog.pool} projects={projects} onClose={close} onSaved={() => saved()} />}
    {isPoolProjectDialog(dialog) && <PoolProjectDialog mode={dialog.type} item={dialog.row.key} pool={dialog.pool} projects={projects} onClose={close} onSaved={() => saved()} />}
  </>
}

function renderActionDialogs({ dialog, projects, close, closeConnect, connected, pending, error, confirm }: DialogProps) {
  return <>
    {dialog?.type === "connect" && <VaultOAuthDialog keyId={dialog.row.key.id} onClose={closeConnect} onConnected={connected} />}
    {isConfirmDialog(dialog) && <ConfirmDialog
      open title={confirmTitle(dialog, projects)} message={confirmMessage(dialog, projects)} confirmLabel={confirmLabel(dialog)} pending={pending} error={error} onClose={close} onConfirm={() => void confirm()} />}
  </>
}

function successMessage(dialog: Dialog): string | null {
  const messages: Record<string, string> = {
    add: "Key saved",
    bulk: "Keys shared",
    "keyless-defaults": "Free providers ready",
    rotate: "Key rotated",
    create: "Key shared with the project",
    copy: "Copied to the project",
    edit: "Limits saved",
    settings: "Key settings saved",
    team: "Team mapping saved",
    assign: "Key shared with the project",
    unassign: "Removed from the project",
  }
  if ("pool" in dialog && dialog.type === "delete") return "Limits deleted"
  if (dialog.type === "delete") return "Key deleted"
  if (dialog.type === "disconnect") return hasRow(dialog) && isBalanceKey(dialog.row) ? "Balance disconnected" : "Key disconnected"
  return messages[dialog.type] ?? null
}

/** Dialog variants that carry a vault row; bulk and keyless-defaults do not. */
function hasRow(dialog: Dialog): dialog is Extract<Dialog, { row: VaultRow }> {
  return "row" in dialog
}

function confirmLabel(dialog: Exclude<Dialog, { type: "add" }>): string {
  if (!hasRow(dialog)) return "Confirm"
  if (dialog.type === "unassign") return "Remove from project"
  if (dialog.type === "disconnect") return "Disconnect"
  return "pool" in dialog ? "Delete limits" : "Delete key"
}

function confirmTitle(dialog: Exclude<Dialog, { type: "add" }>, projects: VaultProject[]): string {
  if (!hasRow(dialog)) return "Confirm"
  if (dialog.type === "unassign" && "pool" in dialog) return `Remove from ${projects.find((project) => project.id === dialog.pool.project_id)?.name ?? "the project"}`
  if (dialog.type === "disconnect") return "Disconnect"
  return "pool" in dialog ? "Delete limits" : `Delete key ${dialog.row.key.label}`
}

/** What deleting one key also removes: its balance connection and every project's access. */
function deleteKeyMessage(row: VaultRow, projects: VaultProject[]): string {
  const ids = [...new Set(row.pools.flatMap((pool) => pool.project_id ? [pool.project_id] : []))]
  const names = [...new Set(ids.map((id) => resolveVaultProjectName(id, projects)))].sort((a, b) => a.localeCompare(b))
  const impact = names.length ? ` ${names.join(", ")} ${names.length === 1 ? "loses" : "lose"} access to ${providerTypeName(row.key.provider_type)}` : ""
  const balance = row.balance ? " and its balance connection" : ""
  return `Delete this key${balance}${impact ? `.${impact}` : ""}`
}

function confirmMessage(dialog: Exclude<Dialog, { type: "add" }>, projects: VaultProject[]): string {
  if (!hasRow(dialog)) return "Confirm this change"
  if (dialog.type === "unassign") return `${providerTypeName(dialog.row.key.provider_type)} calls stop in this project. The key stays on Provider keys`
  if (dialog.type === "disconnect") {
    return isBalanceKey(dialog.row)
      ? `Polyweb stops reading your ${providerTypeName(dialog.row.key.provider_type)} account balance. Calls keep using the API key`
      : "Disconnect this key"
  }
  if ("pool" in dialog) return "The project stops using this key, and these limits are deleted. The key stays on Provider keys. This cannot be undone"
  return deleteKeyMessage(dialog.row, projects)
}
