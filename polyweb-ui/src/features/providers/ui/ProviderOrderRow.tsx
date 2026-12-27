import type { DragEvent, ReactNode } from "react"
import { Link } from "react-router"
import { cn } from "cn"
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
  /** True on the last ranked row when disabled rows sit below it. */
  dividerAfter?: boolean
  onToggle: (enabled: boolean) => void
  onMove: (direction: "up" | "down") => void
  onDragStart: (event: DragEvent) => void
  onDragEnd: () => void
  onDragOver: (event: DragEvent) => void
  onDrop: (event: DragEvent) => void
}

function systemOffNote(canEditSystem: boolean | undefined) {
  return <>Off in system.{canEditSystem && <Link className="block w-fit whitespace-nowrap text-[var(--signal)] underline" to="/system/providers">Turn on in System Providers</Link>}</>
}

/** Why this provider is not serving the operation, under its name. */
function providerNote(props: ProviderOrderRowProps, enabled: boolean, opLabel: string) {
  const { provider, operation, canEditSystem } = props
  const systemOff = Boolean(provider && (provider.killSwitch || !provider.systemEnabledOperations.includes(operation)))
  if (props.inOrder === false) {
    return <span className="block text-[12px] text-[var(--muted)]">
      {systemOff
        ? <>Not in the {opLabel} order. {systemOffNote(canEditSystem)}</>
        : props.poolOperations
          ? <>Not in the {opLabel} order. Turn it on to add it to the end</>
          : <>This project does not allow {opLabel} for it</>}
    </span>
  }
  if (enabled) return null
  return <span className="block text-[12px] text-[var(--muted)]">
    Off for {opLabel}. {systemOff ? systemOffNote(canEditSystem)
      : provider ? "Not available for this project" : "Provider status is not available"}
  </span>
}

function orderCell(props: ProviderOrderRowProps) {
  const { item, index, count, canConfigure, pending } = props
  if (!props.ranked) return <td><span aria-label="Not in dispatch order" className="text-[var(--muted)]">—</span></td>
  return (
    <td>
      <ReorderHandle label={item.name} rank={index + 1} count={count} canEdit={canConfigure}
        pending={pending} onMove={props.onMove} onDragStart={props.onDragStart} onDragEnd={props.onDragEnd} />
    </td>
  )
}

function providerCell(props: ProviderOrderRowProps, enabled: boolean, disabled: boolean, opLabel: string) {
  const { item, provider } = props
  return (
    <td>
      <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <ProviderBadge
          providerId={providerIdentity(item.provider).id}
          name={providerIdentity(item.provider).name}
          className={cn("shrink-0 whitespace-nowrap", disabled && "text-[var(--muted)]")}
          logoClassName={disabled ? "size-4 opacity-60" : "size-4"}
        />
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

function rowClassName(dragging: boolean | undefined, target: boolean, dividerAfter?: boolean): string {
  const state = dragging ? "relative bg-[var(--raised)] shadow-lg" : target ? "shadow-[inset_0_2px_0_var(--signal)]" : ""
  // Collapsed-border tables favor the upper cell's bottom border (CSS 2.1 §17.6.2.1),
  // so the subtle group divider sits on the last ranked row rather than the first disabled row.
  const divider = dividerAfter ? "[&>td]:border-b-[var(--border-subtle)]" : ""
  return ["h-[46px]", state, divider].filter(Boolean).join(" ")
}

function healthCell(provider: ProviderTypeView | undefined, disabled: boolean) {
  return (
    <td className={disabled ? "text-[var(--muted)]" : undefined}>
      <HealthStatus health={provider?.healthStatus ?? null} checkedAt={provider?.healthCheckedAt ?? null} />
    </td>
  )
}

export function ProviderOrderRow(props: ProviderOrderRowProps) {
  const { item, operation, target, dragging } = props
  const opLabel = operation === "search" ? "Search" : "Fetch"
  const enabled = operationEnabled(props)
  const disabled = !props.ranked || !enabled
  return (
    <tr
      data-provider={item.provider}
      data-disabled={disabled ? "true" : undefined}
      onDragOver={props.ranked ? props.onDragOver : undefined}
      onDrop={props.ranked ? props.onDrop : undefined}
      className={rowClassName(dragging, target, props.dividerAfter)}
    >
      {orderCell(props)}
      {providerCell(props, enabled, disabled, opLabel)}
      <td className={disabled ? "text-[var(--muted)]" : undefined}>{poolCell(props)}</td>
      <td className="tabular-nums text-[var(--muted)]">{providerCallCost(props.provider, operation, item.keyless)}</td>
      {healthCell(props.provider, disabled)}
      {props.showOperation !== false && <td>{operationCell(props, enabled, opLabel)}</td>}
      <td className="fs-cell-actions">{props.menu}</td>
    </tr>
  )
}
