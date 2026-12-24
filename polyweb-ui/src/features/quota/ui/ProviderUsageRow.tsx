import { catalogFree, catalogQuotaInfo } from "../model/catalogQuota"
import { useMemo, useState } from "react"
import type { ReactNode } from "react"
import { Button } from "@/shared/ui/button"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { Tag } from "@/shared/ui/Tag"
import { OAuthStatusTag } from "@/shared/ui/OAuthStatusTag"
import { manualQuotaScopeOf, type KeyBalance } from "../model/keyBalances"
import { balanceRowSpan, isKeyBalanceExhausted, keyStatusBadge, orderKeysByTeam, singleTeamCoversPool } from "../model/teamKeyBalances"
import { nativeLeftText } from "../model/numberText"
import { manualDefaults, hideRowRefresh, keyBalancePrefill, confirmedRowCeiling } from "../model/providerUsageFacts"
import type { DashboardQuota, ProviderAuthLimits, ProviderLimits, UsdConversionProfile } from "@/domains/dashboard"
import type { BackendManualQuotaPayload } from "@/domains/dashboard/api/manualQuotaWire"
import type { ProviderConfig } from "@/domains/providers"
import { manualUnit, manualUnitFromNative, type ManualUnit } from "../model/manualQuotaUnit"
import type { ProviderCardView } from "../model/providerCardView"
import { providerInfo, type BalancePrefill } from "../model/providerInfo"
import { rateBarRows, rateWindowFacts, type RateBarRow } from "../model/rateBarRows"
import { confirmedFree } from "../model/quotaReporting"
import { operationAvailable } from "../model/usdCardModel"
import { canSetKeyBalance } from "../model/quotaEligibility"
import { BALANCE_ENTRY_ACTION } from "../model/quotaLabels"
import { refreshNote } from "../model/refreshNote"
import { useManualQuota, type ManualQuotaOverlay } from "../model/useManualQuota"
import { useProviderLimits } from "../model/useProviderLimits"
import { ProviderCardActions } from "./ProviderCardActions"
import { ProviderCardMenu, type CardModal } from "./ProviderCardMenu"
import { ProviderCardModals } from "./ProviderCardModals"
import { ProviderLimitsCell } from "./ProviderLimitsCell"
import { CreditLimitCell } from "./CreditLimitCell"
import { BalanceCell } from "./BalanceCell"
import { FigureLine } from "./FigureLine"
import { creditProfile, emptyBalanceText, keyNotes, keySourceText, nativeFigure, providerBalance, providerNotes, shownBalance, type ProviderBalance } from "../model/balanceFigure"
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

/** One key's own balance; `notes` are the provider notes when no "All keys" figure carries them. */
function keyBalanceCell(input: {
  providerId: string
  key: KeyBalance
  profile: UsdConversionProfile | null
  now: number
  notes: string[]
}): ReactNode {
  const { providerId, key, profile, now, notes } = input
  const b = key.balance
  if (b === null) return null
  const out = isKeyBalanceExhausted(providerId, b)
  if (!out && b.remaining === null) return null
  const figure = b.remaining === null ? null : nativeFigure(b.remaining, b.allowance, b.unit, profile)
  const caption = out ? (b.remaining === null ? null : nativeLeftText(b.remaining, b.unit)) : (b.manualAnchor ? "Manual" : null)
  const details = [keySourceText(b), figure?.usd, ...new Set([...keyNotes(b.remaining, b.allowance), ...notes])]
  return <BalanceCell figure={figure} status={null} out={out} stale={b.stale === true} teamLabel={key.teamPoolLabel ?? null}
    caption={[caption]} details={details} observedAt={b.observedAt} now={now} />
}

interface TableRowsInput {
  providerId: string
  keys: KeyBalance[]
  keyStatus: ReactNode
  refresh: ReactNode
  identity: ReactNode
  limitsFor: (key: KeyBalance | null, showTier: boolean) => ReactNode
  creditFor: (key: KeyBalance | null) => ReactNode
  actions: ReactNode
  menu: ReactNode
  oauthActions: ReactNode
  measured: boolean
  keyless: boolean
  balanceFor: (key: KeyBalance | null, lead: boolean) => ReactNode
  onSetKeyBalance: (key: KeyBalance) => void
}

/** OAuth control of one row; a keyless row keeps it only where the retired allowance card showed it. */
function keyOAuthActions(key: KeyBalance | null, actions: ReactNode, status: ReactNode, measured: boolean): ReactNode {
  if (key === null) return measured ? actions : null
  if (key.authMode !== "oauth" || key.oauthConnected !== false) return null
  return status == null ? actions : null
}

function keyManualAction(providerId: string, key: KeyBalance | null, onSelect: (key: KeyBalance) => void): ReactNode {
  if (!canSetKeyBalance(providerId, key) || key === null) return null
  return <Button type="button" variant="outline" size="sm" className="max-xl:px-1.5 max-xl:text-[11px]" onClick={() => onSelect(key)} aria-label={`Set balance for ${key.label}`}>{BALANCE_ENTRY_ACTION}</Button>
}

function keyLabel(providerId: string, key: KeyBalance | null, status: ReactNode, keyless: boolean): ReactNode {
  if (key === null) return status ?? <span className="text-[var(--muted)]">{keyless ? "No key needed" : "No keys"}</span>
  const badge = keyStatusBadge(providerId, key)
  return <span className="inline-flex flex-wrap items-center gap-x-1.5 gap-y-0.5 xl:flex-nowrap xl:gap-2 xl:whitespace-nowrap">
    <span className="min-w-0 max-xl:break-words">{key.label}</span>
    {badge !== null && <Tag tone={badge.tone}>{badge.label}</Tag>}
    {key.authMode === "oauth" && key.oauthConnected === false && <OAuthStatusTag status="disconnected" />}
  </span>
}

function actionsContainerClass(hasRefresh: boolean, hasKeyManual: boolean): string {
  const layout = hasRefresh
    ? "xl:inline-flex xl:items-center xl:justify-end xl:gap-2 max-xl:inline-grid max-xl:auto-cols-max max-xl:items-center max-xl:gap-x-1 max-xl:gap-y-0.5 max-xl:[&>:not(:first-child)]:row-start-1"
    : "inline-flex items-center justify-end gap-1 xl:gap-2"
  return hasKeyManual ? `${layout} md:max-xl:[&_[data-refresh-label]]:sr-only` : layout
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
      <div className={actionsContainerClass(input.refresh !== null, input.keyManual !== null)}>
        {input.refresh !== null ? (
          <>
            <span className={`inline-block w-16 shrink-0 truncate text-right text-[12px] text-[var(--muted)] max-xl:col-start-1 max-xl:col-span-2 max-xl:row-start-2 max-xl:w-auto max-xl:max-w-24 max-xl:justify-self-end max-xl:text-[10.5px] max-xl:leading-tight${rowStatus === null ? " max-xl:hidden" : ""}`}>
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
        <div className="flex w-6 shrink-0 items-center justify-center xl:w-8 max-xl:[&_button]:size-6">{input.menu}</div>
      </div>
    </td>
  )
}

interface RowBalanceInput {
  provider: ProviderBalance
  statement: string | null
  notes: string[]
  observedAt: string | null
  manual: boolean
  stale: boolean
  teamLabel: string | null
  empty: string
  now: number
}

function rowBalanceDetails(b: RowBalanceInput, figureUsd: string | null, lead: boolean): (string | null)[] {
  return lead && b.provider !== null ? [b.statement, figureUsd, ...b.notes] : []
}

/** The provider balance on the lead row; other rows show their quiet state. */
function rowBalanceCell(b: RowBalanceInput, lead: boolean): ReactNode {
  const { figure, status } = shownBalance(lead ? b.provider : null)
  const caption = figure !== null && b.manual ? "Manual" : null
  return <BalanceCell figure={figure} status={status ?? b.empty} stale={lead && b.stale} teamLabel={b.teamLabel}
    caption={[caption]} details={rowBalanceDetails(b, figure?.usd ?? null, lead)}
    observedAt={figure === null ? null : b.observedAt} now={b.now} />
}

/**
 * The provider-wide balance beside the key rows, never in a key's own Balance
 * cell, unless one key's own balance already states it. A free tier is
 * already the Free tag.
 */
function providerTotal(provider: ProviderBalance, keys: KeyBalance[], view: ProviderCardView): ProviderBalance {
  if (provider === null || keys.length === 0) return null
  if (!("figure" in provider)) return view.model.state === "unmetered" ? null : provider
  return soleKeyIsPool(keys, view) || singleTeamCoversPool(keys, view) ? null : provider
}

/** Exactly one key states its own balance, and it equals the provider pool. */
function soleKeyIsPool(keys: KeyBalance[], view: ProviderCardView): boolean {
  const owned = keys.filter((key) => key.balance?.remaining != null)
  const pool = view.auth.aggregate_pool?.remaining
  return owned.length === 1 && pool != null && Number(owned[0]?.balance?.remaining) === Number(pool)
}

/** A provider the retired card measured: a percent, rate rows, or an unpriced Tavily fraction. */
function measuredView(view: ProviderCardView): boolean {
  const credits = view.nativeDisplay?.credits
  return view.model.percentRemaining !== null || view.hasRateRows || (credits?.remaining != null && credits.allowance != null)
}

/** A keyed row is free only when its own rail is: a paid key on a keyless-active rail is not. */
function keyedRailFree(catalog: ProviderConfig | undefined, keyedAuth: ProviderAuthLimits): boolean {
  return catalogFree(catalog, "keyed") ?? confirmedFree(keyedAuth)
}

/** The rate windows of the shown rails for the details popover: the active rail, else every rail the table shows. */
function popoverWindows(view: ProviderCardView, auths: ProviderAuthLimits[]): RateBarRow[] {
  if (view.rule.noRateBars) return []
  const rowsOf = (auth: ProviderAuthLimits) => rateBarRows(auth.rate_progress, auth === view.auth ? view.fetchAvailable : operationAvailable(auth, "fetch"), view.rule.sharedRateBars)
  const active = rowsOf(view.auth)
  return active.length > 0 ? active : auths.flatMap(rowsOf)
}

/** The rails the key rows show: one per auth mode of the keys, or the active rail without keys. */
function shownAuths(limits: ProviderLimits, view: ProviderCardView, keys: KeyBalance[]): ProviderAuthLimits[] {
  const modes = new Set(keys.map((key) => (key.authMode === "keyless" ? "keyless" : "keyed")))
  return modes.size === 0 ? [view.auth] : [...modes].map((mode) => limits.auths.find((a) => a.auth_mode === mode) ?? view.auth)
}

/** The provider-wide balance under the provider badge, labelled for every key. */
function allKeysNode(total: NonNullable<ProviderBalance>, details: (string | null)[]): ReactNode {
  const { figure, status } = shownBalance(total)
  return <div title={[details[0], figure?.usd, ...details.slice(1)].filter(Boolean).join("\n")} className="mt-1 flex flex-col text-[12px] leading-tight max-md:items-end">
    <span className="text-[11px] text-[var(--muted)]">All keys</span>
    {figure === null ? <span className="whitespace-nowrap text-[var(--muted)]">{status}</span> : <FigureLine figure={figure} />}
  </div>
}

interface LimitSpans { credit: number; rate: number; showTier: boolean }

/** The Credit / Balance limit and Rate limits cells a row starts; a span of 0 leaves the cell to an earlier row's span. */
function limitCells(input: TableRowsInput, key: KeyBalance | null, at: LimitSpans): ReactNode {
  return <>
    {at.credit > 0 && <td rowSpan={at.credit} data-label="Credit / Balance limit" className="align-middle">{input.creditFor(key)}</td>}
    {at.rate > 0 && <td rowSpan={at.rate} data-label="Rate limits" className="align-middle">{input.limitsFor(key, at.showTier)}</td>}
  </>
}

/**
 * The spans of one row's limit cells. Rate limits span keys of one rail; the
 * credit cell spans them only when no key states its own allowance, which a
 * provider-wide cap would otherwise hide.
 */
function limitSpans(rows: (KeyBalance | null)[], index: number, firstKeyed: number): LimitSpans {
  const sameAuth = rows.length <= 1 || rows.every((k) => k?.authMode === rows[0]?.authMode)
  const hasPerKeyCredit = rows.some((k) => k?.balance?.allowance != null || (k?.allocations?.length ?? 0) > 0)
  const sharedCredit = sameAuth && !hasPerKeyCredit
  const spanOf = (shared: boolean): number => (!shared ? 1 : index === 0 ? rows.length : 0)
  return { credit: spanOf(sharedCredit), rate: spanOf(sameAuth), showTier: index === firstKeyed }
}

function keyTableRows(input: TableRowsInput): ReactNode {
  const ordered = orderKeysByTeam(input.keys)
  const rows: (KeyBalance | null)[] = ordered.length ? ordered : [null]
  const hasKeys = ordered.length > 0
  const firstKeyed = rows.findIndex((k) => (k === null ? !input.keyless : k.authMode !== "keyless"))
  const lead = Math.max(firstKeyed, 0)
  return rows.map((key, index) => {
    const balanceSpan = balanceRowSpan(rows, index)
    return (
      <tr key={key?.keyId ?? "empty"} data-provider={input.providerId} data-key-continuation={index > 0 ? "true" : undefined}>
        {index === 0 && <td rowSpan={rows.length} data-label="Provider" className="fs-cell-strong whitespace-nowrap align-middle md:w-px">{input.identity}</td>}
        <td data-label="Key" className="align-middle xl:whitespace-nowrap">{keyLabel(input.providerId, key, input.keyStatus, input.keyless)}</td>
        {balanceSpan > 0 && <td rowSpan={balanceSpan} data-label="Balance" className="align-middle">{input.balanceFor(key, index === lead)}</td>}
        {limitCells(input, key, limitSpans(rows, index, firstKeyed))}
        {rowActionsCell({
          isFirst: index === 0,
          hasKeys,
          refresh: input.refresh,
          actions: input.actions,
          keyManual: keyManualAction(input.providerId, key, input.onSetKeyBalance),
          keyStatus: input.keyStatus,
          oauthAction: keyOAuthActions(key, input.oauthActions, input.keyStatus, input.measured),
          menu: input.menu,
        })}
      </tr>
    )
  })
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

function rowActionsNode(props: ProviderUsageRowProps, controller: ReturnType<typeof useProviderLimits>, keyRefresh: boolean): ReactNode {
  const refreshSkipped = hideRowRefresh(props.view, controller, keyRefresh)
  const syncNote = props.view.refreshable ? refreshNote(controller, props.view.reports) : null
  return refreshSkipped && syncNote === null ? null : <ProviderCardActions providerName={props.providerName} syncing={controller.syncing} updatedAt={controller.updatedAt} onSync={() => void controller.syncNow()} refreshSkipped={refreshSkipped} syncNote={syncNote} />
}

function rowMenuNode(providerName: string, view: ProviderCardView, flags: { menuManual: boolean; free: boolean }, onOpen: (m: CardModal) => void): ReactNode {
  const historyAllowed = !(flags.free && view.auth.rate_progress.some((entry) => entry.source === "local_attempts"))
  return !flags.menuManual && flags.free && !historyAllowed ? null : <ProviderCardMenu providerName={providerName} manualEligible={flags.menuManual} alwaysMenu budgetAllowed={!flags.free} historyAllowed={historyAllowed} onOpenModal={onOpen} />
}

interface BalanceCtx {
  providerId: string
  view: ProviderCardView
  provider: ProviderBalance
  profile: UsdConversionProfile | null
  statement: string | null
  notes: string[]
  now: number
  free: boolean
  keyedFree: boolean
}

function authIsStale(auth: ProviderAuthLimits): boolean {
  return Boolean(auth.aggregate_pool?.stale) || Boolean(auth.detail?.stale)
}

function fallbackObservedAt(key: KeyBalance | null, pool: ProviderAuthLimits["aggregate_pool"]): string | null {
  return key?.balance?.observedAt ?? pool?.observed_at ?? null
}

function fallbackStaleFlag(key: KeyBalance | null, auth: ProviderAuthLimits): boolean {
  return key === null ? authIsStale(auth) : Boolean(key.balance?.stale)
}

function fallbackFreeFlag(ctx: BalanceCtx, key: KeyBalance | null): boolean {
  return key !== null && key.authMode !== "keyless" ? ctx.keyedFree : ctx.free
}

function fallbackBalanceInput(ctx: BalanceCtx, key: KeyBalance | null): RowBalanceInput {
  const pool = ctx.view.auth.aggregate_pool
  return {
    provider: key === null ? ctx.provider : null,
    statement: ctx.statement,
    notes: ctx.notes,
    manual: Boolean(pool?.manual_anchor),
    stale: fallbackStaleFlag(key, ctx.view.auth),
    teamLabel: key?.teamPoolLabel ?? null,
    observedAt: fallbackObservedAt(key, pool),
    now: ctx.now,
    empty: emptyBalanceText(ctx.providerId, key, ctx.view.keyless, fallbackFreeFlag(ctx, key)),
  }
}

function renderKeyBalanceCell(ctx: BalanceCtx, total: ProviderBalance, key: KeyBalance | null, lead: boolean): ReactNode {
  const owned = key === null ? null : keyBalanceCell({
    providerId: ctx.providerId,
    key,
    profile: ctx.profile,
    now: ctx.now,
    notes: total === null ? ctx.notes : [],
  })
  return owned ?? rowBalanceCell(fallbackBalanceInput(ctx, key), lead)
}

interface LimitsCellCtx {
  providerId: string; providerName: string; limits: ProviderLimits; view: ProviderCardView; ceiling: string | null; rateTierSlot: ReactNode
}

/** The rail one key row reads: its own auth mode, else the active rail. */
function rowAuthOf(ctx: LimitsCellCtx, key: KeyBalance | null): ProviderAuthLimits {
  const mode = key === null ? null : (key.authMode === "keyless" ? "keyless" : "keyed")
  return mode ? (ctx.limits.auths.find((a) => a.auth_mode === mode) ?? ctx.view.auth) : ctx.view.auth
}

function renderKeyCreditCell(ctx: LimitsCellCtx, key: KeyBalance | null): ReactNode {
  return <CreditLimitCell providerName={ctx.providerName} view={ctx.view} auth={rowAuthOf(ctx, key)} keyBalance={key} />
}

function renderKeyLimitsCell(ctx: LimitsCellCtx, key: KeyBalance | null, showTier: boolean): ReactNode {
  const rowAuth = rowAuthOf(ctx, key)
  const keylessRow = key?.authMode === "keyless" || rowAuth.auth_mode === "keyless"
  return <ProviderLimitsCell providerId={ctx.providerId} view={ctx.view} auth={rowAuth}
    confirmedCeiling={keylessRow ? null : ctx.ceiling} rateTierSlot={!keylessRow && showTier ? ctx.rateTierSlot : null} />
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
  const base = catalogQuotaInfo(providerInfo(view.auth, providerId, view.rule.wholeRequests, ceiling ?? undefined), props.catalogProvider, view.auth.auth_mode)
  const info = { ...base, facts: [...base.facts, ...rateWindowFacts(popoverWindows(view, [view.auth]), view.rule.sharedRateTitle)] }
  const infoFor = (keys: KeyBalance[]) => ({ ...base, facts: [...base.facts, ...rateWindowFacts(popoverWindows(view, shownAuths(limits, view, keys)), view.rule.sharedRateTitle)] })
  const free = catalogFree(props.catalogProvider, view.auth.auth_mode) ?? view.free
  const keyedFree = keyedRailFree(props.catalogProvider, keyedAuth)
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
  const provider = providerBalance(view)
  const profile = creditProfile(view)
  const notes = providerNotes(view)
  const identityOf = (total: ProviderBalance, keys: KeyBalance[]) => <><div className="flex items-center gap-1 xl:gap-2 whitespace-nowrap">
    <ProviderBadge providerId={providerId} name={providerName} className="whitespace-nowrap max-xl:gap-1" logoClassName="max-xl:size-3.5" />
    {free && <Tag tone="neutral" className="max-xl:px-1 max-xl:text-[10px]">Free</Tag>}
    <ProviderInfoPopover providerId={providerId} providerName={providerName} info={infoFor(keys)} auth={view.auth}
      {...(view.nativeDisplay === null ? {} : { nativeDisplay: view.nativeDisplay })} />
  </div>{total !== null && allKeysNode(total, [info.statement, ...notes])}{modals}</>
  // Only a row without keys shows the provider-wide balance; a key without its own balance shows its quiet state.
  const balanceCtx = { providerId, view, provider, profile, statement: info.statement, notes, now, free, keyedFree }
  const balanceFor = (total: ProviderBalance) => (key: KeyBalance | null, lead: boolean) => renderKeyBalanceCell(balanceCtx, total, key, lead)
  const rateTierSlot = rateTierControl(props, keyedAuth, setConfirmedTier)
  const limitsCtx = { providerId, providerName, limits, view, ceiling, rateTierSlot }
  const limitsFor = (key: KeyBalance | null, showTier: boolean) => renderKeyLimitsCell(limitsCtx, key, showTier)
  const creditFor = (key: KeyBalance | null) => renderKeyCreditCell(limitsCtx, key)
  const measured = measuredView(view)
  const renderTable = (keys: KeyBalance[], keyStatus: ReactNode, refresh: ReactNode, reload = () => Promise.resolve()) => {
    const menuManual = manualEligible && !free && !keys.some((key) => canSetKeyBalance(providerId, key))
    const menu = rowMenuNode(providerName, view, { menuManual, free }, (next) => { setActiveKey(null); setModal(next) })
    const total = providerTotal(provider, keys, view)
    return keyTableRows({
      providerId, keys, keyStatus, refresh, identity: identityOf(total, keys), limitsFor, creditFor, menu, oauthActions, measured,
      // Without keys, a provider the retired card measured keeps its own Refresh.
      actions: rowActionsNode(props, controller, props.keyBalances != null && (keys.length > 0 || !measured)), keyless: view.keyless, balanceFor: balanceFor(total), onSetKeyBalance: (key) => { setActiveKey({ key, reload }); setModal("manual") },
    })
  }
  return props.keyBalances == null ? renderTable([], null, null) : (
    <KeyBalancesLayoutScope.Provider value={{ compact: true, actionsTarget: null, renderTable }}>
      <KeyBalancesRefreshScope.Provider value={view.refreshable}>{props.keyBalances}</KeyBalancesRefreshScope.Provider>
    </KeyBalancesLayoutScope.Provider>
  )
}
