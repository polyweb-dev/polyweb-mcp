import { useSearchParams } from "react-router"
import { LoadingRows } from "@/shared/ui/LoadingRows"
import { providerTypeName } from "@/domains/providers"
import type { ProviderTypeView } from "@/domains/providers"
import type { OrderOperation, OrderProvider, OrderStrategy, OrderUpdate, ProjectOrder } from "@/domains/routing"
import { reorderProviderPriority } from "@/shared/lib/reorderProviderPriority"
import { Button } from "@/shared/ui/button"
import { EmptyState } from "@/shared/ui/EmptyState"
import { PillTabs } from "@/shared/ui/PillTabs"
import { PillTabsPanel } from "@/shared/ui/PillTabsPanel"
import { Section } from "@/shared/ui/Section"
import { TabsList, TabsTrigger } from "@/shared/ui/tabs"
import { useProviderOrder } from "../model/useProviderOrder"
import type { ProviderOrderContext } from "../model/providerOrderContext"
import { ProviderOrderRows } from "./ProviderOrderRows"
import { ProviderOrderToolbar } from "./ProviderOrderToolbar"

export type { ProviderOrderContext } from "../model/providerOrderContext"

function nameOf(id: string, providers: readonly ProviderTypeView[]): string {
  return providers.find((provider) => provider.providerType === id)?.name ?? providerTypeName(id)
}

function showOperationColumn(context: ProviderOrderContext, data: ProjectOrder): boolean {
  if (context.isOwner || (!context.poolOperations && context.canConfigure)) return true
  return (["search", "fetch"] as const).some((operation) => data[operation].providers.some((item) => {
    const provider = context.providers.find((provider) => provider.providerType === item.provider)
    return provider !== undefined && !provider.effectiveOperations.includes(operation)
  }))
}

/**
 * Providers this project holds that are not in this operation's order.
 *
 * They are the same kind of row as the rest -- a provider of this project --
 * so they go in the table as unranked rows rather than in a loose list below
 * it, where the same switch sat a thousand pixels from the On column.
 */
function outsideOrder(ids: string[], context: ProviderOrderContext): OrderProvider[] {
  // With pool slots, only providers whose pool reaches this project can be
  // turned on here, so the rest stay out of the table exactly as before.
  const shown = context.poolOperations ? ids.filter((id) => context.poolOperations?.(id)) : ids
  return shown.map((id) => ({ provider: id, name: nameOf(id, context.providers), callCostUsd: null, keyless: false }))
}

/** Copy for a project with no provider at all for this operation. */
function emptyDescription(context: ProviderOrderContext, opLabel: string, hasOutside: boolean) {
  return context.isOwner
    ? <>Set up a provider{context.addCapacity || hasOutside ? " below" : ""} and turn on {opLabel}. Providers you set up appear here in calling order</>
    : <>No provider of this project allows {opLabel}. Ask {context.ownerContact ?? "the provider owner"} to turn on {opLabel}</>
}

/** The update that restores this order: its strategy, and its exact list when it was custom. */
function previousUpdate(order: { strategy: OrderStrategy; providers: readonly { provider: string }[] }): OrderUpdate {
  return order.strategy === "custom"
    ? { strategy: "custom", order: order.providers.map((item) => item.provider) }
    : { strategy: order.strategy }
}

/** Self-contained R3 section; the vault lane supplies owner and pool slots through context. */
export function ProviderOrderSection({ context }: { context: ProviderOrderContext }) {
  const { projectId, canConfigure } = context
  const [searchParams, setSearchParams] = useSearchParams()
  const operation: OrderOperation = searchParams.get("operation") === "fetch" ? "fetch" : "search"
  const orderState = useProviderOrder(projectId, context.revision)
  const { state, pending, undo, save } = orderState
  if (state.status === "loading") return <LoadingRows label="Loading the order…" rows={4} />
  if (state.status === "error") return <div role="alert"><p>Cannot load the provider order</p><Button variant="outline" size="form" onClick={() => void orderState.reload()}>Retry</Button></div>
  const data = state.data
  const order = data[operation]
  const opLabel = operation === "search" ? "Search" : "Fetch"
  const outside = outsideOrder(order.notAllowed, context)
  const canServe = order.providers.some((item) =>
    context.providers.find((provider) => provider.providerType === item.provider)?.effectiveOperations.includes(operation))
  const change = (strategy: OrderStrategy) => {
    if (strategy !== order.strategy) void save(operation, { strategy }, previousUpdate(order))
  }
  const move = async (source: string, target: string) => {
    const ids = order.providers.map((item) => item.provider)
    const next = reorderProviderPriority(ids, source, target)
    if (ids.join("|") !== next.join("|")) await save(operation, { strategy: "custom", order: next }, previousUpdate(order))
  }
  return (
    <Section title="Provider order" className="[&>div:first-child]:min-h-0">
      <PillTabs ariaLabel="Provider order operations" idPrefix="provider-order" value={operation}
        onValueChange={(value) => {
          if (value !== "search" && value !== "fetch") return
          setSearchParams((previous) => {
            const next = new URLSearchParams(previous)
            next.set("operation", value)
            return next
          }, { replace: true })
        }}
        options={[{ value: "search", label: `Search ${data.search.providers.length}` }, { value: "fetch", label: `Fetch ${data.fetch.providers.length}` }]}>
        <div className="flex items-center justify-between gap-4">
          <TabsList variant="pill" aria-label="Provider order operations">
            {(["search", "fetch"] as const).map((tab) => <TabsTrigger key={tab} value={tab}
              id={`provider-order-tab-${tab}`} aria-controls={`provider-order-panel-${tab}`}>
              {tab === "search" ? "Search" : "Fetch"}{" "}
              <span className="rounded bg-[var(--raised)] px-1 tabular-nums text-[var(--muted)]">{data[tab].providers.length}</span>
            </TabsTrigger>)}
          </TabsList>
          <div className="flex h-8 items-center gap-3">
            {undo?.operation === operation && <Button variant="outline" size="sm" disabled={pending} onClick={() => void save(operation, undo.update, null)}>Undo</Button>}
            {order.providers.length > 0 && <ProviderOrderToolbar operation={operation} order={order} disabled={!canConfigure || pending} pending={pending} onChange={change} />}
          </div>
        </div>
        {(["search", "fetch"] as const).map((tab) => <PillTabsPanel key={tab} value={tab}>
          <div className="space-y-3 pt-3">
            {!canServe && order.providers.length > 0 && <div role="status" className="flex items-center justify-between gap-3 rounded border border-[var(--border-subtle)] bg-[var(--raised)] px-3 py-2 text-[13px]">
              <span>No provider can serve {opLabel} in this project</span>
              {context.isOwner && context.addCapacity && <Button variant="outline" size="sm" onClick={context.addCapacity}>Add capacity</Button>}
            </div>}
            {order.providers.length === 0
              ? <EmptyState title={`No provider serves ${opLabel} yet`} description={emptyDescription(context, opLabel, outside.length > 0)} />
              : <div className="flex justify-between gap-4 text-[13px] text-[var(--muted)]">
                <p>Calls use providers from top to bottom. Providers that are down are skipped, and degraded ones move later</p>
              </div>}
            {(order.providers.length > 0 || outside.length > 0) &&
              <ProviderOrderRows key={operation} context={context} order={order} operation={operation} pending={pending} move={move} showOperation={showOperationColumn(context, data)}
                outside={outside} />}
          </div>
        </PillTabsPanel>)}
      </PillTabs>
    </Section>
  )
}
