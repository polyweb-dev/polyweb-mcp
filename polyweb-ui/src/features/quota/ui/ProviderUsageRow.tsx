import { catalogFree, catalogQuotaInfo } from "../model/catalogQuota"
import { useMemo, useState } from "react"
import type { ReactNode } from "react"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { Tag } from "@/shared/ui/Tag"
import { OAuthStatusTag } from "@/shared/ui/OAuthStatusTag"
import { formatDateTime, formatRelativeTime } from "@/shared/lib/formatTime"
import type { KeyBalance } from "../model/keyBalances"
import { nativeLeftText } from "../model/numberText"
import { manualDefaults, rowBalance, hideRowRefresh } from "../model/providerUsageFacts"
import type { DashboardQuota, ProviderLimits } from "@/domains/dashboard"
import type { ProviderConfig } from "@/domains/providers"
import { manualUnit, type ManualUnit } from "../model/manualQuotaUnit"
import type { ProviderCardView } from "../model/providerCardView"
import { providerInfo, type BalancePrefill } from "../model/providerInfo"
import { refreshNote } from "../model/refreshNote"
import { useManualQuota } from "../model/useManualQuota"
import { useProviderLimits } from "../model/useProviderLimits"
import { ProviderCardActions } from "./ProviderCardActions"
import { ProviderCardMenu, type CardModal } from "./ProviderCardMenu"
import { ProviderCardModals } from "./ProviderCardModals"
import type { OAuthSlotArgs } from "../model/oauthSlot"
import { cardEstimates } from "../model/providerCardFunds"
import { ProviderInfoPopover } from "./ProviderInfoPopover"
import { KeyBalancesLayoutScope, KeyBalancesRefreshScope } from "../model/keyBalanceContext"

export interface ProviderUsageRowProps {
  catalogProvider?: ProviderConfig
  providerId: string
  providerName: string
  limits: ProviderLimits
  view: ProviderCardView
  refreshDashboard: () => Promise<void>
  manualEligible: boolean
  keyBalances?: ReactNode
  providers?: ProviderConfig[]
  providerUnits?: Readonly<Record<string, ManualUnit>>
  observed?: Record<string, BalancePrefill>
  latestQuota?: DashboardQuota
  renderOAuthActions?: (args: OAuthSlotArgs) => ReactNode
}

function keyBalanceText(key: KeyBalance | null, fallback: string | null): string {
  const amount = key?.balance?.remaining == null ? null : nativeLeftText(key.balance.remaining, key.balance.unit)
  if (amount !== null) return amount
  if (fallback !== null) return fallback
  return "—"
}

/** Why a balance shows a dash, as a hover hint; nothing when a value shows. */
function balanceHint(key: KeyBalance | null, fallback: string | null): string | undefined {
  return keyBalanceText(key, fallback) === "—" ? "The provider has not reported a balance yet. Connect a balance or refresh" : undefined
}

function keyRefreshTime(key: KeyBalance | null, now: number): ReactNode {
  const observedAt = key?.balance?.observedAt
  const timestamp = observedAt ? Date.parse(observedAt) : NaN
  return <span title={observedAt ? formatDateTime(observedAt) : "Not checked yet. Refresh to read it from the provider"}>
    {observedAt && Number.isFinite(timestamp) ? formatRelativeTime(timestamp, now) : "—"}
  </span>
}

interface TableRowsInput {
  keys: KeyBalance[]
  keyStatus: ReactNode
  refresh: ReactNode
  identity: ReactNode
  actions: ReactNode
  menu: ReactNode
  oauthActions: ReactNode
  fallback: string | null
  now: number
}

function keyOAuthActions(key: KeyBalance | null, actions: ReactNode, status: ReactNode): ReactNode {
  if (key === null) return null
  if (key.authMode !== "oauth" || key.oauthConnected !== false) return null
  return status == null ? actions : null
}

function keyLabel(key: KeyBalance | null, status: ReactNode): ReactNode {
  return <span className="inline-flex flex-wrap items-center gap-2">
    {key?.label ?? status ?? "No keys"}
    {key?.authMode === "oauth" && key.oauthConnected === false && <OAuthStatusTag status="disconnected" />}
  </span>
}

function rowActionsCell(input: {
  isFirst: boolean
  hasKeys: boolean
  refresh: ReactNode
  actions: ReactNode
  keyStatus: ReactNode
  oauthAction: ReactNode
  menu: ReactNode
}): ReactNode {
  if (!input.isFirst) {
    return (
      <td className="fs-cell-actions align-middle">
        <div className="inline-flex items-center justify-end gap-2">
          {input.oauthAction}
          <div className="w-8 shrink-0" />
        </div>
      </td>
    )
  }
  const rowStatus = input.hasKeys ? input.keyStatus : null
  return (
    <td className="fs-cell-actions align-middle">
      <div className="inline-flex items-center justify-end gap-2">
        {input.refresh !== null ? (
          <>
            <span className="inline-block w-16 shrink-0 truncate text-right text-[12px] text-[var(--muted)]">
              {rowStatus}
            </span>
            {input.refresh}
          </>
        ) : (
          rowStatus
        )}
        {input.actions}
        {input.oauthAction}
        <div className="w-8 shrink-0">{input.menu}</div>
      </div>
    </td>
  )
}

function keyTableRows(input: TableRowsInput): ReactNode {
  const rows: (KeyBalance | null)[] = input.keys.length ? input.keys : [null]
  const hasKeys = input.keys.length > 0
  return rows.map((key, index) => (
    <tr key={key?.keyId ?? "empty"}>
      {index === 0 && <td rowSpan={rows.length} className="fs-cell-strong whitespace-nowrap align-middle">{input.identity}</td>}
      <td className="align-middle">{keyLabel(key, input.keyStatus)}</td>
      <td className="tnum whitespace-nowrap align-middle" title={balanceHint(key, hasKeys ? null : input.fallback)}>
        {keyBalanceText(key, hasKeys ? null : input.fallback)}
      </td>
      <td className="tnum whitespace-nowrap align-middle text-[var(--muted)]">{keyRefreshTime(key, input.now)}</td>
      {rowActionsCell({
        isFirst: index === 0,
        hasKeys,
        refresh: input.refresh,
        actions: input.actions,
        keyStatus: input.keyStatus,
        oauthAction: keyOAuthActions(key, input.oauthActions, input.keyStatus),
        menu: input.menu,
      })}
    </tr>
  ))
}

/**
 * One compact row of a provider that reports no usage: the logo, the name,
 * one quiet status, Refresh when the provider can be read, and the same `…`
 * menu as a card. A keyless provider has nothing to refresh.
 */
export function ProviderUsageRow(props: ProviderUsageRowProps): ReactNode {
  const { providerId, providerName, limits, view, refreshDashboard, manualEligible } = props
  const [modal, setModal] = useState<CardModal>(null)
  const [now] = useState(() => Date.now())
  const [, setPaired] = useState(false)
  const controller = useProviderLimits({ providerId, limits, refreshDashboard, historyOpen: modal === "history" })
  const manualState = useManualQuota(providerId, manualEligible)
  const defaults = useMemo(() => manualDefaults(manualState.manual), [manualState.manual])
  const info = catalogQuotaInfo(providerInfo(view.auth, providerId, view.rule.wholeRequests), props.catalogProvider, view.auth.auth_mode)
  const free = catalogFree(props.catalogProvider, view.auth.auth_mode) ?? view.free
  const status = rowBalance(view)
  const note = view.refreshable ? refreshNote(controller, view.reports) : null
  const estimates = cardEstimates(providerId, props.latestQuota, view.model, manualState.estimate)
  const oauthActions = props.renderOAuthActions?.({ providerId, providerName, ...estimates, onPairedChange: setPaired })
  const modals = <ProviderCardModals
        providerId={providerId}
        providerName={providerName}
        modal={modal}
        manualEligible={manualEligible}
        unit={manualUnit(view.auth, providerId)}
        defaults={defaults}
        manual={manualState}
        controller={controller}
        auth={view.auth}
        fetchAvailable={view.fetchAvailable}
        creditMode={info.creditMode}
        providers={props.providers}
        providerUnits={props.providerUnits}
        observed={props.observed}
        refreshDashboard={refreshDashboard}
        onClose={() => setModal(null)}
      />
  const identity = <><div className="flex items-center gap-2 whitespace-nowrap">
    <ProviderBadge providerId={providerId} name={providerName} className="whitespace-nowrap" />
    {free && <Tag tone="neutral">Free</Tag>}
    <ProviderInfoPopover providerId={providerId} providerName={providerName} info={info} auth={view.auth}
      {...(view.nativeDisplay === null ? {} : { nativeDisplay: view.nativeDisplay })} />
  </div>{modals}</>
  const actions = <ProviderCardActions providerName={providerName} syncing={controller.syncing}
      updatedAt={controller.updatedAt} onSync={() => void controller.syncNow()}
      refreshSkipped={hideRowRefresh(view, controller, props.keyBalances != null)}
      syncNote={note === status ? null : note} />
  const menu = <ProviderCardMenu providerName={providerName} manualEligible={manualEligible && !free} alwaysMenu
      budgetAllowed={!free} historyAllowed={!(free && view.auth.rate_progress.some((entry) => entry.source === "local_attempts"))}
      onOpenModal={setModal} />
  const renderTable = (keys: KeyBalance[], keyStatus: ReactNode, refresh: ReactNode) => {
    if (view.keyless && keys.length === 0 && keyStatus == null) return null
    const fallback = view.keyless || (keys.length === 0 && props.keyBalances != null) ? null : status
    return keyTableRows({ keys, keyStatus, refresh, identity, actions, menu, oauthActions, fallback, now })
  }
  return props.keyBalances == null ? renderTable([], null, null) : (
    <KeyBalancesLayoutScope.Provider value={{ compact: true, actionsTarget: null, renderTable }}>
      <KeyBalancesRefreshScope.Provider value={view.refreshable}>{props.keyBalances}</KeyBalancesRefreshScope.Provider>
    </KeyBalancesLayoutScope.Provider>
  )
}
