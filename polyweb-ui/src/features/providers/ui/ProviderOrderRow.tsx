import type { DragEvent, ReactNode } from "react"
import { providerCallCost, providerIdentity } from "@/domains/providers"
import type { ProviderTypeView } from "@/domains/providers"
import type { OrderOperation, OrderProvider } from "@/domains/routing"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { ReorderHandle } from "@/shared/ui/ReorderHandle"
import { Switch } from "@/shared/ui/Switch"
import { Tag } from "@/shared/ui/Tag"
import { HealthStatus } from "@/shared/ui/HealthStatus"

export interface ProviderOrderRowProps {
  item: OrderProvider
  provider?: ProviderTypeView
  operation: OrderOperation
  index: number
  count: number
  ranked: boolean
  canConfigure: boolean
  pending: boolean
  target: boolean
  dragging?: boolean
  canEditSystem?: boolean
  pool?: ReactNode
  menu?: ReactNode
  poolOperations?: readonly OrderOperation[]
  isOwner?: boolean
  showOperation?: boolean
  /** False for a provider this project holds but has not put in this order. */
  inOrder?: boolean
  onToggle: (enabled: boolean) => void
  onMove: (direction: "up" | "down") => void
  onDragStart: (event: DragEvent) => void
  onDragEnd: () => void
  onDragOver: (event: DragEvent) => void
  onDrop: (event: DragEvent) => void
}

/** Why this provider is not serving the operation, under its name. */
function providerNote(props: ProviderOrderRowProps, enabled: boolean, opLabel: string) {
  const { provider, operation, canEditSystem } = props
  if (props.inOrder === false) {
    return <span className="block text-[12px] text-[var(--muted)]">
      {props.poolOperations
        ? <>Not in the {opLabel} order. Turn it on to add it to the end</>
        : <>This project does not allow {opLabel} for it</>}
    </span>
  }
  if (enabled) return null
  const systemOff = provider && (provider.killSwitch || !provider.systemEnabledOperations.includes(operation))
  return <span className="block text-[12px] text-[var(--muted)]">
    Off for {opLabel}. {systemOff ? <>Off in system. {canEditSystem && <a className="text-[var(--signal)] underline" href="/system/providers">Turn on in System Providers</a>}</>
      : provider ? "Not available for this project" : "Provider status is not available"}
  </span>
}

function providerCell(props: ProviderOrderRowProps, enabled: boolean, opLabel: string) {
  const { item, provider } = props
  return (
    <td>
        <span className="flex items-center gap-2">
          <ProviderBadge providerId={providerIdentity(item.provider).id} name={providerIdentity(item.provider).name} logoClassName={props.inOrder === false ? "size-4 opacity-60 grayscale" : "size-4"} />
          {item.keyless && <Tag>No key needed</Tag>}
          {provider?.killSwitch && <Tag tone="warning">Disabled by system</Tag>}
        </span>
        {providerNote(props, enabled, opLabel)}
    </td>
  )
}

function poolCell(props: ProviderOrderRowProps) {
  // A provider outside this order is not drawing on a pool for it.
  if (props.inOrder === false) return "—"
  if (props.item.keyless && !props.poolOperations) return "—"
  return props.pool ?? "—"
}

function operationCell(props: ProviderOrderRowProps, enabled: boolean, opLabel: string) {
  if (!props.poolOperations) return <Tag>Off</Tag>
  if (!props.isOwner) return <Switch checked={enabled} disabled ariaLabel={`Use ${props.item.name} for ${opLabel}`} onChange={props.onToggle} />
  return <Switch checked={props.poolOperations.includes(props.operation)} disabled={props.pending} ariaLabel={`Use ${props.item.name} for ${opLabel}`} onChange={props.onToggle} />
}

function operationEnabled(props: ProviderOrderRowProps): boolean {
  // A provider outside this order is off for it, whatever the catalog allows.
  if (props.inOrder === false) return false
  if (props.provider) return props.provider.effectiveOperations.includes(props.operation)
  return props.poolOperations?.includes(props.operation) ?? false
}

function rowClassName(dragging: boolean | undefined, target: boolean, inOrder: boolean): string {
  const state = dragging ? "relative bg-[var(--raised)] shadow-lg" : target ? "shadow-[inset_0_2px_0_var(--signal)]" : ""
  // Out of the order reads as greyed through text colour alone. No opacity on
  // the row or its cells: opacity composites every descendant, so it would dim
  // the switch too, and the switch is what puts the provider back in the order.
  const muted = inOrder ? "" : "[&_td]:text-[var(--muted)]"
  return `h-[46px] ${state} ${muted}`
}

function healthCell(provider: ProviderTypeView | undefined) {
  return <td><HealthStatus health={provider?.healthStatus ?? null} checkedAt={provider?.healthCheckedAt ?? null} /></td>
}

export function ProviderOrderRow(props: ProviderOrderRowProps) {
  const { item, operation, index, count, canConfigure, pending, target, dragging } = props
  const opLabel = operation === "search" ? "Search" : "Fetch"
  const enabled = operationEnabled(props)
  return (
    <tr data-provider={item.provider} onDragOver={props.ranked ? props.onDragOver : undefined} onDrop={props.ranked ? props.onDrop : undefined}
      className={rowClassName(dragging, target, props.inOrder !== false)}>
      <td>{props.ranked ? <ReorderHandle label={item.name} rank={index + 1} count={count} canEdit={canConfigure}
        pending={pending} onMove={props.onMove} onDragStart={props.onDragStart} onDragEnd={props.onDragEnd} />
        : <span aria-label="Not in dispatch order" className="text-[var(--muted)]">—</span>}</td>
      {providerCell(props, enabled, opLabel)}
      <td>{poolCell(props)}</td>
      <td className="tabular-nums text-[var(--muted)]">{providerCallCost(props.provider, operation, item.keyless)}</td>
      {healthCell(props.provider)}
      {props.showOperation !== false && <td>{operationCell(props, enabled, opLabel)}</td>}
      <td className="fs-cell-actions">{props.menu}</td>
    </tr>
  )
}
