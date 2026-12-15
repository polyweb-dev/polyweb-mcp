import { useContext, useRef, useState } from "react"
import { getProviderOwner, hasPermission, listProjectPools, detachProjectPool, PROJECT_PERMISSIONS, SYSTEM_PERMISSIONS, useProjectScope, useProjectsOptional } from "@/domains/projects"
import type { ProjectAccess, ProjectPool, ProviderOwner } from "@/domains/projects"
import { providerTypeName } from "@/domains/providers"
import { assignKeyPool, deleteKeyPool } from "@/domains/vault"
import type { ProviderTypeView } from "@/domains/providers"
import { ApiError } from "@/shared/api/http"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import type { ScopedResource } from "@/shared/lib/useScopedResource"
import { NotificationsContext } from "@/shared/notifications/context"
import { ModalPlacementContext } from "@/shared/ui/modalPlacement"
import { PageHeader } from "@/shared/ui/PageHeader"
import type { RenderAddCapacity } from "../model/addCapacitySlot"
import { useProjectProvidersController } from "../model/useProjectProvidersController"
import { usePoolOperation } from "../model/usePoolOperation"
import { ProjectCapacityDialog } from "./ProjectCapacityDialog"
import { ProjectProvidersContent } from "./ProjectProvidersContent"
import { ProviderOwnerLine } from "./ProviderOwnerLine"

type Dialog = { type: "add"; provider?: string } | { type: "edit"; pool: ProjectPool }

function renderDialogs({ isOwner, dialog, projectId, projectName, missing, close, saved, renderAddCapacity }: {
  isOwner: boolean
  dialog: Dialog | null
  projectId: string
  projectName: string
  missing: ProviderTypeView[]
  close: () => void
  saved: () => void
  renderAddCapacity: RenderAddCapacity
}) {
  return <>
    {/* Setting up a provider opens as a side panel beside the provider list. */}
    <ModalPlacementContext.Provider value="side">
    {isOwner && dialog !== null && <ProjectCapacityDialog
      projectId={projectId} projectName={projectName} providers={missing}
      provider={dialog.type === "add" ? dialog.provider : undefined} pool={dialog.type === "edit" ? dialog.pool : undefined}
      onClose={close} onSaved={saved} renderAddCapacity={renderAddCapacity} />}
    </ModalPlacementContext.Provider>
  </>
}

function undoFailed(name: string) {
  return `${name} could not be added back. Add it again from Provider keys`
}

/** The confirmation toast after the side panel saves. */
function savedMessage(dialog: Dialog | null) {
  if (dialog?.type === "edit") return `${providerTypeName(dialog.pool.provider_type)} limits saved`
  return dialog?.provider ? `${providerTypeName(dialog.provider)} turned on for this project` : "Provider turned on for this project"
}

function withoutCapacity(providers: readonly ProviderTypeView[], pools: readonly ProjectPool[]) {
  return providers.filter((provider) => !provider.killSwitch && provider.systemEnabledOperations.length > 0 &&
    !pools.some((pool) => pool.provider_type === provider.providerType))
}

function providersForDialog(dialog: Dialog | null, providers: ProviderTypeView[], missing: ProviderTypeView[]) {
  if (dialog?.type !== "add" || !dialog.provider) return missing
  return providers.filter((provider) => provider.providerType === dialog.provider || missing.includes(provider))
}

function isCapacityOwner(owner: ScopedResource<ProviderOwner | null>, access: ProjectAccess | null, accountId: string) {
  return owner.status === "ready" && owner.data?.user_id === accountId &&
    hasPermission(access, PROJECT_PERMISSIONS.providersSupply)
}

function operationNotice(operation: ReturnType<typeof usePoolOperation>) {
  return operation.error ? <p role="alert">{operation.error}</p> : null
}

export function ProjectProvidersPage({ accountId, renderAddCapacity }: {
  accountId: string
  /** Key-and-pool flow the app shell supplies; Keys and pools owns it. */
  renderAddCapacity: RenderAddCapacity
}) {
  const { projectId, project, accessState, refreshAccess } = useProjectScope()
  const { systemAccess } = useProjectsOptional()
  const access = accessState.status === "ready" ? accessState.data : null
  const canConfigure = hasPermission(access, PROJECT_PERMISSIONS.providersConfigure)
  const isAdmin = access?.roles.includes("project_admin") ?? false
  const controller = useProjectProvidersController({ accountId, projectId })
  const owner = useScopedResource({ scopeKey: `${accountId}:${projectId}:owner`, load: (signal) => getProviderOwner(projectId, signal) })
  const pools = useScopedResource({ scopeKey: `${accountId}:${projectId}:pools`, load: (signal) => listProjectPools(projectId, signal) })
  const [dialog, setDialog] = useState<Dialog | null>(null)
  const [error, setError] = useState<string | null>(null)
  const notifications = useContext(NotificationsContext)
  const [revision, setRevision] = useState(0)
  const isOwner = isCapacityOwner(owner, access, accountId)
  const providers = controller.view.status === "ready" ? controller.view.data.providers : []
  const poolRows = pools.status === "ready" ? pools.data : []
  const missing = withoutCapacity(providers, poolRows)
  const dialogProviders = providersForDialog(dialog, providers, missing)
  const reload = () => {
    controller.reloadAll()
    void pools.reload()
    void owner.reload()
    refreshAccess()
    setRevision((value) => value + 1)
  }
  const operation = usePoolOperation(reload)
  // Removing saves at once; Undo in the toast assigns the same key back. The
  // toast outlives the page, so an Undo failure is a toast too. Once the toast
  // closes without Undo, the detached entry is deleted, so no orphan
  // "Unassigned" row is left on Provider keys; the key itself stays.
  const unassigning = useRef(new Set<string>())
  const unassign = async (pool: ProjectPool) => {
    if (unassigning.current.has(pool.pool_id)) return
    unassigning.current.add(pool.pool_id)
    setError(null)
    // Close a live Search/Fetch Undo now: pressing it during removal would edit the entry being removed.
    operation.retire(pool.pool_id)
    const name = providerTypeName(pool.provider_type)
    try {
      await detachProjectPool(projectId, pool.pool_id)
      reload()
      notifications?.showToast(`${name} removed from this project`, "success", {
        action: {
          label: "Undo",
          onAction: () => void assignKeyPool(pool.pool_id, projectId).then(reload, () => notifications.showToast(undoFailed(name), "error")),
        },
        // A failed delete only leaves the Unassigned row, which Provider keys can still delete.
        onDismiss: () => void deleteKeyPool(pool.pool_id).catch(() => undefined),
      })
    } catch (failure) {
      setError(failure instanceof ApiError && failure.status === 404 ? "This action is not available yet" : "The key could not be removed from the project. Try again")
    } finally {
      unassigning.current.delete(pool.pool_id)
    }
  }
  return <section className="flex flex-1 flex-col space-y-6">
    <PageHeader title="Providers" description="Which providers this project calls, in what order, and the key behind each one" />
    <ProviderOwnerLine owner={owner} projectId={projectId} accountId={accountId} isAdmin={isAdmin}
      canConfigure={canConfigure} onClaimed={reload} />
    {operationNotice(operation)}
    {error && <p role="alert">{error}</p>}
    <ProjectProvidersContent projectId={projectId} accountId={accountId} revision={revision} controller={controller} owner={owner} pools={pools}
      missing={missing} isOwner={isOwner} canConfigure={canConfigure} canEditSystem={hasPermission(systemAccess, SYSTEM_PERMISSIONS.settingsWrite)} reload={reload}
      add={(provider) => setDialog({ type: "add", provider })}
      edit={(pool) => setDialog({ type: "edit", pool })}
      unassign={(pool) => void unassign(pool)}
      changeOperation={operation.toggle} operationPending={operation.pending} />
    {renderDialogs({ isOwner, dialog, projectId, projectName: project?.name ?? "this project", missing: dialogProviders,
      close: () => setDialog(null), saved: () => {
        if (dialog?.type === "edit") operation.closeUndo(dialog.pool.pool_id)
        notifications?.showToast(savedMessage(dialog), "success")
        setDialog(null)
        reload()
      }, renderAddCapacity })}
  </section>
}
