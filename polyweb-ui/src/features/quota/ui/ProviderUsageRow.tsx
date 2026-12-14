import { catalogFree, catalogQuotaInfo } from "../model/catalogQuota"
import { useMemo, useState } from "react"
import type { ReactNode } from "react"
import { Button } from "@/shared/ui/button"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { Tag } from "@/shared/ui/Tag"
import { OAuthStatusTag } from "@/shared/ui/OAuthStatusTag"
import { formatDateTime, formatRelativeTime } from "@/shared/lib/formatTime"
import { manualQuotaScopeOf, type KeyBalance } from "../model/keyBalances"
import { nativeLeftText } from "../model/numberText"
import { manualDefaults, rowBalance, hideRowRefresh, keyBalancePrefill, confirmedRowCeiling } from "../model/providerUsageFacts"
import type { DashboardQuota, ProviderAuthLimits, ProviderLimits } from "@/domains/dashboard"
import type { BackendManualQuotaPayload } from "@/domains/dashboard/api/manualQuotaWire"
import type { ProviderConfig } from "@/domains/providers"
import { manualUnit, manualUnitFromNative, type ManualUnit } from "../model/manualQuotaUnit"
import type { ProviderCardView } from "../model/providerCardView"
import { providerInfo, type BalancePrefill } from "../model/providerInfo"
import { canSetKeyBalance } from "../model/quotaEligibility"
import { BALANCE_ENTRY_ACTION } from "../model/quotaLabels"
import { refreshNote } from "../model/refreshNote"
import { useManualQuota, type ManualQuotaOverlay } from "../model/useManualQuota"
import { useProviderLimits } from "../model/useProviderLimits"
import { ProviderCardActions } from "./ProviderCardActions"
import { ProviderCardMenu, type CardModal } from "./ProviderCardMenu"
import { ProviderCardModals } from "./ProviderCardModals"
import { ProviderLimitsCell } from "./ProviderLimitsCell"
import type { OAuthSlotArgs, RateTierSlotArgs } from "../model/oauthSlot"
import { TAVILY_CEILING_OF_ENV, cardEstimates } from "../model/providerCardFunds"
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
  renderRateTier?: (args: RateTierSlotArgs) => ReactNode
}

interface ActiveKeyModal { key: KeyBalance; reload: () => Promise<void> }
interface ConfirmedTier { ceiling: string; providerId: string; authMode: string | null }

function keyBalanceText(key: KeyBalance | null, fallback: string | null): string {
  const amount = key?.balance?.remaining == null ? null : nativeLeftText(key.balance.remaining, key.balance.unit)
  if (amount !== null) return amount
  if (fallback !== null) return fallback
  return "—"
}

function keyBalanceCell(key: KeyBalance | null, fallback: string | null): ReactNode {
  const text = keyBalanceText(key, fallback)
  if (key?.balance?.source !== "vendor_402") return text
  return <span className="inline-flex flex-col max-md:items-end leading-tight"><span className="font-medium text-[var(--status-danger)]">Out of credits</span>{text !== "—" && <span className="text-[11px] text-[var(--muted)]">{text}</span>}</span>
}

function keyRefreshTime(key: KeyBalance | null, now: number): ReactNode {
  const observedAt = key?.balance?.observedAt
  const timestamp = observedAt ? Date.parse(observedAt) : NaN
  return <span title={observedAt ? formatDateTime(observedAt) : undefined}>
    {observedAt && Number.isFinite(timestamp) ? formatRelativeTime(timestamp, now) : "—"}
  </span>
}

interface TableRowsInput {
  providerId: string
  keys: KeyBalance[]
  keyStatus: ReactNode
  refresh: ReactNode
  identity: ReactNode
  limitsFor: (key: KeyBalance | null, showTier: boolean) => ReactNode
  actions: ReactNode
  menu: ReactNode
  oauthActions: ReactNode
  fallback: string | null
  keyless: boolean
  now: number
  onSetKeyBalance: (key: KeyBalance) => void
}

function keyOAuthActions(key: KeyBalance | null, actions: ReactNode, status: ReactNode): ReactNode {
  if (key === null) return null
  if (key.authMode !== "oauth" || key.oauthConnected !== false) return null
  return status == null ? actions : null
}

function keyManualAction(providerId: string, key: KeyBalance | null, onSelect: (key: KeyBalance) => void): ReactNode {
  if (!canSetKeyBalance(providerId, key) || key === null) return null
  return <Button type="button" variant="outline" size="sm" className="max-xl:px-1.5 max-xl:text-[11px]" onClick={() => onSelect(key)} aria-label={`Set balance for ${key.label}`}>{BALANCE_ENTRY_ACTION}</Button>
}

function keyLabel(key: KeyBalance | null, status: ReactNode, keyless: boolean): ReactNode {
  if (key === null) return status ?? <span className="text-[var(--muted)]">{keyless ? "No key needed" : "No keys"}</span>
  return <span className="inline-flex items-center gap-2 whitespace-nowrap">
    {key.label}
    {key.authMode === "oauth" && key.oauthConnected === false && <OAuthStatusTag status="disconnected" />}
  </span>
}

function rowActionsCell(input: {
  isFirst: boolean
  hasKeys: boolean
  refresh: ReactNode
  actions: ReactNode
  keyManual: ReactNode
  keyStatus: ReactNode
  oauthAction: ReactNode
  menu: ReactNode
}): ReactNode {
  if (!input.isFirst) {
    if (input.keyManual === null && input.oauthAction === null) return <td className="fs-cell-actions align-middle" />
    return (
      <td className="fs-cell-actions align-middle">
        <div className="inline-flex items-center justify-end gap-1 xl:gap-2">
          {input.keyManual}
          {input.oauthAction}
          <div className="hidden w-6 xl:w-8 shrink-0 md:block" />
        </div>
      </td>
    )
  }
  const rowStatus = input.hasKeys ? input.keyStatus : null
  if ([input.refresh, rowStatus, input.actions, input.keyManual, input.oauthAction, input.menu].every((v) => v == null)) {
    return <td className="fs-cell-actions align-middle" />
  }
  return (
    <td className="fs-cell-actions align-middle">
      <div className={`inline-flex items-center justify-end gap-1 xl:gap-2${input.refresh && input.keyManual ? " max-xl:flex-wrap max-xl:max-w-[106px]" : ""}`}>
        {input.refresh !== null ? (
          <>
            <span className={`inline-block w-16 max-xl:w-auto max-xl:max-w-16 shrink-0 truncate text-right text-[12px] text-[var(--muted)]${rowStatus === null ? " max-xl:hidden" : ""}`}>
              {rowStatus}
            </span>
            {input.refresh}
          </>
        ) : (
          rowStatus
        )}
        {input.actions}
        {input.keyManual}
        {input.oauthAction}
        <div className="w-6 xl:w-8 shrink-0">{input.menu}</div>
      </div>
    </td>
  )
}

function keyTableRows(input: TableRowsInput): ReactNode {
  const rows: (KeyBalance | null)[] = input.keys.length ? input.keys : [null]
  const hasKeys = input.keys.length > 0
  const sameAuth = rows.length <= 1 || rows.every((k) => k?.authMode === rows[0]?.authMode)
  const firstKeyed = rows.findIndex((k) => (k === null ? !input.keyless : k.authMode !== "keyless"))
  return rows.map((key, index) => (
    <tr key={key?.keyId ?? "empty"} data-key-continuation={index > 0 ? "true" : undefined}>
      {index === 0 && <td rowSpan={rows.length} data-label="Provider" className="fs-cell-strong w-px whitespace-nowrap align-middle">{input.identity}</td>}
      <td data-label="Key" className="whitespace-nowrap align-middle">{keyLabel(key, input.keyStatus, input.keyless)}</td>
      <td data-label="Balance" className="tnum whitespace-nowrap align-middle">
        {keyBalanceCell(key, hasKeys ? null : input.fallback)}
      </td>
      {(!sameAuth || index === 0) && <td rowSpan={sameAuth ? rows.length : 1} data-label="Limits" className="align-middle">{input.limitsFor(key, index === firstKeyed)}</td>}
      <td data-label="Last refresh" className="tnum whitespace-nowrap align-middle text-[var(--muted)]">{keyRefreshTime(key, input.now)}</td>
      {rowActionsCell({
        isFirst: index === 0,
        hasKeys,
        refresh: input.refresh,
        actions: input.actions,
        keyManual: keyManualAction(input.providerId, key, input.onSetKeyBalance),
        keyStatus: input.keyStatus,
        oauthAction: keyOAuthActions(key, input.oauthActions, input.keyStatus),
        menu: input.menu,
      })}
    </tr>
  ))
}

const wrapManual = (manual: ManualQuotaOverlay, activeKey: ActiveKeyModal | null): ManualQuotaOverlay =>
  activeKey === null ? manual : { ...manual, save: async (p: BackendManualQuotaPayload) => { await manual.save(p); await activeKey.reload() }, remove: async () => { await manual.remove(); await activeKey.reload() } }

function scopeModalProps(activeKey: ActiveKeyModal | null, fallbackAuth: ProviderAuthLimits, providerId: string, observed?: Record<string, BalancePrefill>) {
  const fallback = manualUnit(fallbackAuth, providerId)
  if (activeKey === null) return { unit: fallback, observed, extra: {} as { keyLabel?: string; scopeKey?: string } }
  const prefill = keyBalancePrefill(activeKey.key)
  return { unit: manualUnitFromNative(activeKey.key.balance?.unit) ?? fallback, observed: prefill ? { [providerId]: prefill } : {}, extra: { keyLabel: activeKey.key.label, scopeKey: activeKey.key.keyId } }
}

function rateTierControl(props: ProviderUsageRowProps, tierAuth: ProviderAuthLimits, setTier: (t: ConfirmedTier) => void): ReactNode {
  if (!props.view.rule.rateTier || !props.renderRateTier) return null
  return props.renderRateTier({ providerId: props.providerId, keyed: tierAuth.auth_mode !== "keyless", onConfirmed: (env) => setTier({ ceiling: TAVILY_CEILING_OF_ENV[env], providerId: props.providerId, authMode: tierAuth.auth_mode }) })
}

function rowActionsNode(props: ProviderUsageRowProps, controller: ReturnType<typeof useProviderLimits>, status: string | null): ReactNode {
  const refreshSkipped = hideRowRefresh(props.view, controller, props.keyBalances != null)
  const note = props.view.refreshable ? refreshNote(controller, props.view.reports) : null
  const syncNote = note === status ? null : note
  return refreshSkipped && syncNote === null ? null : <ProviderCardActions providerName={props.providerName} syncing={controller.syncing} updatedAt={controller.updatedAt} onSync={() => void controller.syncNow()} refreshSkipped={refreshSkipped} syncNote={syncNote} />
}

function rowMenuNode(providerName: string, view: ProviderCardView, flags: { menuManual: boolean; free: boolean }, onOpen: (m: CardModal) => void): ReactNode {
  const historyAllowed = !(flags.free && view.auth.rate_progress.some((entry) => entry.source === "local_attempts"))
  return !flags.menuManual && flags.free && !historyAllowed ? null : <ProviderCardMenu providerName={providerName} manualEligible={flags.menuManual} alwaysMenu budgetAllowed={!flags.free} historyAllowed={historyAllowed} onOpenModal={onOpen} />
}

/**
 * One compact row of a provider that reports no usage: the logo, the name,
 * one quiet status, Refresh when the provider can be read, and the same `…`
 * menu as a card. A keyless provider has nothing to refresh.
 */
export function ProviderUsageRow(props: ProviderUsageRowProps): ReactNode {
  const { providerId, providerName, limits, view, refreshDashboard, manualEligible } = props
  const [modal, setModal] = useState<CardModal>(null)
  const [activeKey, setActiveKey] = useState<ActiveKeyModal | null>(null)
  const [confirmedTier, setConfirmedTier] = useState<ConfirmedTier | null>(null)
  const [now] = useState(() => Date.now())
  const [, setPaired] = useState(false)
  const controller = useProviderLimits({ providerId, limits, refreshDashboard, historyOpen: modal === "history" })
  const keyScope = useMemo(() => (activeKey ? manualQuotaScopeOf(activeKey.key) : undefined), [activeKey])
  const canManual = manualEligible || activeKey !== null
  const manualState = useManualQuota(providerId, canManual, keyScope)
  const scopedManual = useMemo(() => wrapManual(manualState, activeKey), [activeKey, manualState])
  const defaults = useMemo(() => manualDefaults(manualState.manual), [manualState.manual])
  const keyedAuth = limits.auths.find((a) => a.auth_mode === "keyed") ?? view.auth
  const ceiling = confirmedRowCeiling(view.rule.rateTier, keyedAuth, confirmedTier, providerId)
  const info = catalogQuotaInfo(providerInfo(view.auth, providerId, view.rule.wholeRequests, ceiling ?? undefined), props.catalogProvider, view.auth.auth_mode)
  const free = catalogFree(props.catalogProvider, view.auth.auth_mode) ?? view.free
  const status = rowBalance(view)
  const estimates = cardEstimates(providerId, props.latestQuota, view.model, manualState.estimate)
  const oauthActions = props.renderOAuthActions?.({ providerId, providerName, ...estimates, onPairedChange: setPaired })
  const scopeModal = scopeModalProps(activeKey, keyedAuth, providerId, props.observed)
  const modals = <ProviderCardModals
        providerId={providerId}
        providerName={providerName}
        modal={modal}
        manualEligible={canManual}
        unit={scopeModal.unit}
        defaults={defaults}
        manual={scopedManual}
        controller={controller}
        auth={view.auth}
        fetchAvailable={view.fetchAvailable}
        creditMode={info.creditMode}
        providers={props.providers}
        providerUnits={props.providerUnits}
        observed={scopeModal.observed}
        refreshDashboard={refreshDashboard}
        {...scopeModal.extra}
        onClose={() => { setModal(null); setActiveKey(null) }}
      />
  const identity = <><div className="flex items-center gap-1 xl:gap-2 whitespace-nowrap">
    <ProviderBadge providerId={providerId} name={providerName} className="whitespace-nowrap max-xl:gap-1" />
    {free && <Tag tone="neutral" className="max-xl:px-1 max-xl:text-[10px]">Free</Tag>}
    <ProviderInfoPopover providerId={providerId} providerName={providerName} info={info} auth={view.auth}
      {...(view.nativeDisplay === null ? {} : { nativeDisplay: view.nativeDisplay })} />
  </div>{modals}</>
  const rateTierSlot = rateTierControl(props, keyedAuth, setConfirmedTier)
  const limitsFor = (key: KeyBalance | null, showTier: boolean): ReactNode => {
    const mode = key === null ? null : (key.authMode === "keyless" ? "keyless" : "keyed")
    const rowAuth = mode ? (limits.auths.find((a) => a.auth_mode === mode) ?? view.auth) : view.auth
    const keylessRow = rowAuth.auth_mode === "keyless"
    return <ProviderLimitsCell providerId={providerId} providerName={providerName} view={view} auth={rowAuth}
      confirmedCeiling={keylessRow ? null : ceiling} rateTierSlot={!keylessRow && showTier ? rateTierSlot : null} />
  }
  const actions = rowActionsNode(props, controller, status)
  const renderTable = (keys: KeyBalance[], keyStatus: ReactNode, refresh: ReactNode, reload = () => Promise.resolve()) => {
    const menuManual = manualEligible && !free && !keys.some((key) => canSetKeyBalance(providerId, key))
    const menu = rowMenuNode(providerName, view, { menuManual, free }, (next) => { setActiveKey(null); setModal(next) })
    const fallback = view.keyless || (keys.length === 0 && props.keyBalances != null) ? null : status
    return keyTableRows({
      providerId, keys, keyStatus, refresh, identity, limitsFor, actions, menu, oauthActions, fallback,
      keyless: view.keyless, now, onSetKeyBalance: (key) => { setActiveKey({ key, reload }); setModal("manual") },
    })
  }
  return props.keyBalances == null ? renderTable([], null, null) : (
    <KeyBalancesLayoutScope.Provider value={{ compact: true, actionsTarget: null, renderTable }}>
      <KeyBalancesRefreshScope.Provider value={view.refreshable}>{props.keyBalances}</KeyBalancesRefreshScope.Provider>
    </KeyBalancesLayoutScope.Provider>
  )
}
