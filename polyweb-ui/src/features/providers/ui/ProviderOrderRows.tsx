import type { OrderOperation, OrderProvider, OperationOrder } from "@/domains/routing"
import { useDragReorder } from "@/shared/lib/useDragReorder"
import { useFlipReorder } from "@/shared/ui/useFlipReorder"
import { ProviderOrderRow } from "./ProviderOrderRow"
import type { ProviderOrderContext } from "../model/providerOrderContext"
import { HelpTip } from "@/shared/ui/HelpTip"

export function ProviderOrderRows(props: {
  context: ProviderOrderContext
  order: OperationOrder
  operation: OrderOperation
  pending: boolean
  showOperation: boolean
  /** Providers this project holds that are not in this operation's order. */
  outside: readonly OrderProvider[]
  move: (source: string, target: string) => Promise<void>
}) {
  const { context, order, operation, pending, move, showOperation, outside } = props
  const drag = useDragReorder(move)
  const isEnabled = (item: OrderProvider) => {
    const provider = context.providers.find((entry) => entry.providerType === item.provider)
    return provider ? provider.effectiveOperations.includes(operation) : true
  }
  const enabled = order.providers.filter(isEnabled)
  const disabled = order.providers.filter((item) => !isEnabled(item))
  // Ranked first, then the order's own disabled rows, then providers that are
  // not in this order at all. All three are the same kind of thing -- a
  // provider of this project -- so they share one table and one set of
  // columns rather than trailing off below it.
  const displayed = [...enabled, ...disabled, ...outside]
  const tbody = useFlipReorder(displayed.map((item) => item.provider).join("|"))
  const inOrderCount = enabled.length + disabled.length
  return (
    <div className="fs-panel relative min-w-0 overflow-x-auto" onDragLeave={drag.leaveList}>
      <table aria-label={`${operation === "search" ? "Search" : "Fetch"} provider order`} className="fs-table table-fixed min-w-[1080px]">
        <colgroup>
          <col className="w-[144px]" /><col className="w-[240px]" /><col />
          <col className="w-[144px]" /><col className="w-[144px]" />
          {showOperation && <col className="w-[96px]" />}<col className="w-[44px]" />
        </colgroup>
        <thead><tr>
          <th scope="col">Order</th><th scope="col">Provider</th><th scope="col" aria-label="Limits">Limits<HelpTip term="Limits">The request rate and, when one is set, the spending budget this project may use through this key</HelpTip></th>
          <th scope="col" title={`Catalog price for one ${operation} with this access mode`}>Cost per call</th>
          <th scope="col" aria-label="Health">Health<HelpTip term="Health">Whether the provider has been answering lately. A slow or erroring provider is tried later; one that is down is skipped until it recovers</HelpTip></th>{showOperation && <th scope="col">On</th>}<th scope="col"><span className="sr-only">Actions</span></th>
        </tr></thead>
        <tbody ref={tbody}>
          {displayed.map((item, index) => {
            return <ProviderOrderRow key={item.provider} item={item} provider={context.providers.find((provider) => provider.providerType === item.provider)} operation={operation} index={index}
              count={enabled.length} ranked={index < enabled.length} canConfigure={context.canConfigure} pending={pending || Boolean(context.operationPending)}
              target={drag.targetId === item.provider} dragging={drag.draggingId === item.provider} canEditSystem={context.canEditSystem} pool={context.renderPool?.(item, operation)} menu={context.renderMenu?.(item)}
              poolOperations={context.poolOperations?.(item.provider)} isOwner={context.isOwner} showOperation={showOperation}
              inOrder={index < inOrderCount}
              dividerAfter={enabled.length > 0 && displayed.length > enabled.length && index === enabled.length - 1}
              onToggle={(enabled) => context.changePoolOperation?.(item.provider, operation, enabled)}
              onMove={(direction) => { const target = enabled[index + (direction === "up" ? -1 : 1)]; if (target) void move(item.provider, target.provider) }}
              onDragStart={(event) => drag.startDrag(item.provider, event)} onDragEnd={drag.clearDrag}
              onDragOver={(event) => drag.dragOver(item.provider, event)} onDrop={(event) => drag.drop(item.provider, event)} />
          })}
        </tbody>
      </table>
    </div>
  )
}
