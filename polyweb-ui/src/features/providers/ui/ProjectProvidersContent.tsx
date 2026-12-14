import { MinusCircle, Pencil } from "lucide-react"
import type { ProjectPool, ProviderOwner } from "@/domains/projects"
import type { ProviderTypeView } from "@/domains/providers"
import type { OrderProvider } from "@/domains/routing"
import type { PoolOperation } from "@/domains/vault"
import { ApiError } from "@/shared/api/http"
import type { ScopedResource } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { EmptyState } from "@/shared/ui/EmptyState"
import { RowActionsMenu } from "@/shared/ui/RowActionsMenu"
import { displayNameFromProfile } from "@/shared/lib/identity"
import type { ProviderOrderContext } from "../model/providerOrderContext"
import type { ProjectProvidersController } from "../model/useProjectProvidersController"
import { ProjectPoolCell } from "./ProjectPoolCell"
import { ProviderOrderSection } from "./ProviderOrderSection"
import { ProvidersWithoutCapacity } from "./ProvidersWithoutCapacity"
import { LoadingRows } from "@/shared/ui/LoadingRows"

interface Props {
  projectId: string
  accountId?: string
  revision: number
  controller: ProjectProvidersController
  owner: ScopedResource<ProviderOwner | null>
  pools: ScopedResource<ProjectPool[]>
  missing: ProviderTypeView[]
  isOwner: boolean
  canConfigure: boolean
  canEditSystem: boolean
  reload: () => void
  add: (provider?: string) => void
  edit: (pool: ProjectPool) => void
  unassign: (pool: ProjectPool) => void
  changeOperation: (pool: ProjectPool, operation: PoolOperation, enabled: boolean) => void
  operationPending: boolean
}

type ReadyProps = Omit<Props, "pools"> & { pools: ProjectPool[]; providers: ProviderTypeView[] }

function findPoolByProvider(pools: readonly ProjectPool[], providerType: string): ProjectPool | undefined {
  return pools.find((pool) => pool.provider_type === providerType)
}

// A nameless owner reads as "the provider owner" in the Ask-copy, never an email.
function ownerContactName(owner: ScopedResource<ProviderOwner | null>): string | null {
  if (owner.status !== "ready" || owner.data === null) return null
  return displayNameFromProfile(owner.data)
}

function renderProviderRowActions(
  item: OrderProvider,
  props: Pick<ReadyProps, "pools" | "isOwner" | "edit" | "unassign">
) {
  if (!props.isOwner) return null
  const pool = findPoolByProvider(props.pools, item.provider)
  if (pool === undefined) return null
  return (
    <RowActionsMenu
      label={`Actions for ${item.name}`}
      actions={[
        { key: "edit", label: "Edit limits", icon: Pencil, onSelect: () => props.edit(pool) },
        { key: "unassign", label: "Remove from project", icon: MinusCircle, danger: true, onSelect: () => props.unassign(pool) },
      ]}
    />
  )
}

function buildProviderOrderContext(props: ReadyProps, ownerContact: string | null): ProviderOrderContext {
  const { projectId, revision, providers, pools, isOwner, canConfigure, canEditSystem, missing } = props
  return {
    projectId,
    revision,
    providers,
    canConfigure,
    ownerContact,
    isOwner,
    canEditSystem,
    addCapacity: missing.length > 0 ? () => props.add() : undefined,
    poolOperations: (provider) => findPoolByProvider(pools, provider)?.operations,
    changePoolOperation: (provider, operation, enabled) => {
      const pool = findPoolByProvider(pools, provider)
      if (pool) props.changeOperation(pool, operation, enabled)
    },
    operationPending: props.operationPending,
    renderPool: (item, operation) => <ProjectPoolCell pool={findPoolByProvider(pools, item.provider)} operation={operation} accountId={props.accountId} />,
    renderMenu: (item) => renderProviderRowActions(item, props),
  }
}

function renderEmptyProviders(isOwner: boolean, ownerContact: string | null) {
  const description = isOwner
    ? "Add provider capacity to use providers"
    : `No provider has capacity yet. Ask ${ownerContact ?? "the provider owner"} to add it`
  return <EmptyState title="No providers yet" description={description} />
}

function renderReadyContent(props: ReadyProps) {
  const { projectId, providers, pools, owner, isOwner, missing } = props
  const ownerContact = ownerContactName(owner)
  return <>
    <ProviderOrderSection key={projectId} context={buildProviderOrderContext(props, ownerContact)} />
    <ProvidersWithoutCapacity providers={missing} isOwner={isOwner} onAdd={props.add} />
    {providers.length === 0 && pools.length === 0 && renderEmptyProviders(isOwner, ownerContact)}
  </>
}

export function ProjectProvidersContent(props: Props) {
  const { controller, pools, reload } = props
  if (controller.view.status === "loading" || pools.status === "loading") return <LoadingRows label="Loading providers…" rows={4} />
  const error = controller.view.status === "error" ? controller.view.error : pools.status === "error" ? pools.error : null
  if (error !== null) return <div role="alert"><p>{error instanceof ApiError && error.status === 404
    ? "Provider capacity is not available yet" : "Providers and capacity could not be loaded"}</p>
    <Button variant="outline" size="form" onClick={reload}>Retry</Button></div>
  if (controller.view.status !== "ready" || pools.status !== "ready") return null
  return renderReadyContent({ ...props, providers: controller.view.data.providers, pools: pools.data })
}
