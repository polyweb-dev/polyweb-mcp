import { createPortal } from "react-dom"
import { RefreshCw } from "lucide-react"
import { useContext, useState } from "react"
import { formatDateTime, formatRelativeTime } from "@/shared/lib/formatTime"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { foldBalanceKeys, listKeyBalances, syncKeyBalance, type KeyBalance } from "../model/keyBalances"
import { uniqueRefreshTargets } from "../model/teamKeyBalances"
import { nativeLeftText } from "../model/numberText"
import { syncText } from "../model/providerRefresh"
import { KeyBalancesLayoutScope, KeyBalancesRefreshScope } from "../model/keyBalanceContext"

const NO_USAGE = syncText({ status: "skipped", reason: "no_usage_endpoint" })

interface KeyBalancesProps {
  providerId: string
  providerName: string
  accountId: string
  isAdmin: boolean
  refreshDashboard: () => Promise<void>
}

function balanceText(key: KeyBalance): string {
  const balance = key.balance
  if (balance?.remaining === null || balance === null) return "—"
  return nativeLeftText(balance.remaining, balance.unit) ?? "—"
}

/**
 * Why a key has no reading yet. Only a key that Refresh can read is told to
 * refresh; a keyless key reports through calls; an OAuth key once connected.
 */
function notCheckedHint(key: KeyBalance, refreshable: boolean): string {
  if (key.authMode === "keyless") return "No balance yet. It updates from the provider's replies to calls"
  if (key.authMode === "oauth" && key.oauthConnected !== true) return "Connect this key to read its balance"
  if (refreshable && canPoll(key)) return "Not checked yet. Refresh to read it from the provider"
  return "The provider has not reported a balance for this key yet"
}

function keyRow(key: KeyBalance, now: number, compact: boolean, refreshable: boolean) {
  const hint = notCheckedHint(key, refreshable)
  const observedAt = key.balance?.observedAt
  const timestamp = observedAt ? Date.parse(observedAt) : NaN
  return (
    <li key={key.keyId} className={compact ? "grid grid-cols-2 gap-4" : "border-t border-[var(--border-subtle)] pt-2"}>
      <span className="min-w-0 break-words"><strong className="font-medium">{key.label}</strong>
        {!compact && <span className="block text-[var(--muted)]" title={balanceText(key) === "—" ? hint : undefined}>{balanceText(key)}</span>}
      </span>
      <span className="text-[var(--muted)]" title={observedAt ? formatDateTime(observedAt) : hint}>
        {observedAt && Number.isFinite(timestamp) ? formatRelativeTime(timestamp, now) : "—"}
      </span>
    </li>
  )
}

function keyList(keys: KeyBalance[], view: { expanded: boolean; now: number; compact: boolean; refreshable: boolean }) {
  if (keys.length > 3 && !view.expanded) return null
  return <ul className="space-y-2">{keys.map((key) => keyRow(key, view.now, view.compact, view.refreshable))}</ul>
}

function refreshResult(results: PromiseSettledResult<unknown>[]): string {
  const notes = results.map((result) => result.status === "fulfilled" ? syncText(result.value) : "Refresh failed")
  // A key that reports no usage (a Parallel API key beside its balance key) does not hide the others.
  const reported = notes.length > 1 ? notes.filter((value) => value !== NO_USAGE) : notes
  return reported.find((value) => value !== "Updated") ?? reported[0] ?? NO_USAGE
}

function canPoll(key: KeyBalance): boolean {
  return key.authMode === "api_key" || (key.authMode === "oauth" && key.oauthConnected === true)
}

function refreshControl(providerName: string, busy: boolean, onRefresh: () => void) {
  return (
    <Button type="button" variant="outline" size="sm" className="max-xl:px-1.5 max-xl:text-[11px]" disabled={busy}
      onClick={onRefresh} aria-label={`Refresh ${providerName} balances`}>
      <RefreshCw aria-hidden="true" className="size-3.5 max-xl:size-3" />
      <span data-refresh-label>{busy ? "Refreshing…" : "Refresh"}</span>
    </Button>
  )
}

function placedRefresh(input: { enabled: boolean; keys: KeyBalance[]; providerName: string;
  busy: boolean; target: HTMLElement | null; onRefresh: () => void }) {
  if (!input.enabled || input.keys.length === 0) return null
  const button = refreshControl(input.providerName, input.busy, input.onRefresh)
  return input.target ? createPortal(button, input.target) : button
}

function tableState(input: {
  keys: KeyBalance[]; refreshable: boolean; providerName: string;
  sync: { busy: boolean; note: string } | null; onRefresh: () => void
}) {
  const button = input.refreshable && input.keys.length > 0
    ? refreshControl(input.providerName, input.sync?.busy === true, input.onRefresh) : null
  const status = input.sync && !input.sync.busy ? <span role="status" title={input.sync.note}>{input.sync.note}</span> : null
  return { status, button }
}

function balanceError(reload: () => void) {
  return <span role="alert" className="text-[12px] text-[var(--status-danger)]">
    Key balances unavailable <button type="button" onClick={reload} className="underline">Retry</button>
  </span>
}

function standardBalances(input: {
  keys: KeyBalance[]; refreshKeys: KeyBalance[]; providerName: string; refreshable: boolean
  compact: boolean; target: HTMLElement | null; sync: { busy: boolean; note: string } | null
  expanded: boolean; setExpanded: (value: boolean) => void; now: number; onRefresh: () => void
}) {
  const { keys, refreshKeys, providerName, refreshable, compact, target, sync, expanded, setExpanded, now, onRefresh } = input
  if (keys.length === 0) return compact ? <div className="grid grid-cols-2 gap-4"><span>—</span><span>—</span></div> : null
  return (
    <div aria-label={`${providerName} key balances`} className="space-y-2 text-[12px]">
      {placedRefresh({ enabled: refreshable, keys: refreshKeys, providerName, busy: sync?.busy === true, target, onRefresh })}
      {sync && !sync.busy && <p role="status">{sync.note}</p>}
      {keys.length > 3 && (
        <button type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)} className="text-[var(--muted)] underline">
          {expanded ? "Hide" : "Show"} {keys.length} keys
        </button>
      )}
      {keyList(keys, { expanded, now, compact, refreshable })}
    </div>
  )
}

export function KeyBalances(props: KeyBalancesProps) {
  const { providerId, providerName, accountId, refreshDashboard } = props
  const refreshable = useContext(KeyBalancesRefreshScope)
  const { compact, actionsTarget, renderTable } = useContext(KeyBalancesLayoutScope)
  const target = actionsTarget
  const [now] = useState(() => Date.now())
  const [expanded, setExpanded] = useState(false)
  const [sync, setSync] = useState<{ busy: boolean; note: string } | null>(null)
  const resource = useScopedResource({
    scopeKey: `key-balances:${accountId}:${providerId}`,
    load: (signal) => listKeyBalances(providerId, signal),
  })

  async function refresh(keys: KeyBalance[]) {
    setSync({ busy: true, note: "" })
    try {
      const targets = uniqueRefreshTargets(keys)
      const results = await Promise.allSettled(targets.map((key) => syncKeyBalance(providerId, key.keyId)))
      const note = refreshResult(results)
      await resource.reload()
      await refreshDashboard()
      setSync({ busy: false, note })
    } catch {
      setSync({ busy: false, note: "Refresh failed" })
    }
  }

  if (resource.status === "loading") {
    const loading = <span role="status" className="text-[12px] text-[var(--muted)]">Loading key balances...</span>
    return renderTable ? renderTable([], loading, null) : loading
  }
  if (resource.status === "error") {
    const error = balanceError(() => void resource.reload())
    return renderTable ? renderTable([], error, null) : error
  }
  const keys = foldBalanceKeys(providerId, resource.data)
  const refreshKeys = keys.filter(canPoll)
  if (renderTable) {
    const { status, button } = tableState({ keys: refreshKeys, refreshable, providerName, sync,
      onRefresh: () => void refresh(refreshKeys) })
    return renderTable(keys, status, button, async () => { await resource.reload() })
  }
  return standardBalances({ keys, refreshKeys, providerName, refreshable, compact, target, sync, expanded, setExpanded, now,
    onRefresh: () => void refresh(refreshKeys) })
}
