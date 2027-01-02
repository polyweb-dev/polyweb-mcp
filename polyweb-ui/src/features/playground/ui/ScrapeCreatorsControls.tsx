import type { ReactNode } from "react"
import { Link } from "react-router"
import { formatCostTotal } from "@/domains/providers"
import { Checkbox } from "@/shared/ui/Checkbox"
import { Select } from "@/shared/ui/select"
import { Tag } from "@/shared/ui/Tag"
import {
  formatPlatformLabel,
  formatSlugLabel,
  isBlockedOption,
  optionKindFor,
  platformsForMode,
  routesForPlatform,
  SCRAPECREATORS_CACHE_MAX_AGE_VALUES,
  type ScrapeCreatorsRouteSpec,
} from "../model/scrapecreatorsCatalog"
import {
  resolveDraftRoute,
  type ScrapeCreatorsCostSummary,
  type ScrapeCreatorsDraft,
  type ScrapeCreatorsPolicy,
} from "../model/scrapecreatorsDraft"
import type { PlaygroundController } from "../model/usePlaygroundController"

const SELECT_CLS =
  "rounded border border-[var(--border-subtle)] bg-[var(--surface)] px-2.5 py-1 text-[12px] text-[var(--text-strong)] outline-none"
const INPUT_CLS =
  "w-full min-w-0 rounded border border-[var(--border-subtle)] bg-[var(--surface)] px-2 py-1 text-[12px] text-[var(--text-strong)] outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]/40 placeholder:text-[var(--muted)]"

function formatEstimateUsd(usd: number): string {
  const formatted = formatCostTotal(usd)
  const match = /^(\$[\d,]+)\.(\d+)$/.exec(formatted)
  return match ? `${match[1]}.${match[2]!.padEnd(4, "0")}` : formatted
}

interface FilterBase {
  id: string
  label: string
  required: boolean
  value: unknown
  onChange: (val: string) => void
}

function renderEnumFilter(args: FilterBase & { choices: readonly string[] }): ReactNode {
  const options = [
    { value: "", label: "Any" },
    ...args.choices.map((choice) => ({ value: choice, label: choice })),
  ]
  return (
    <div key={args.id} className="flex min-w-0 flex-col gap-1 text-[11px] text-[var(--muted)]">
      <label htmlFor={args.id}>{args.label}{args.required ? " *" : ""}</label>
      <Select
        id={args.id}
        ariaLabel={args.label}
        className={`${SELECT_CLS} w-full`}
        value={typeof args.value === "string" ? args.value : ""}
        options={options}
        onValueChange={args.onChange}
      />
    </div>
  )
}

function renderInputFilter(args: FilterBase & { kind: "number" | "integer" | "text" }): ReactNode {
  const isNumeric = args.kind === "number" || args.kind === "integer"
  return (
    <label key={args.id} htmlFor={args.id} className="flex min-w-0 flex-col gap-1 text-[11px] text-[var(--muted)]">
      <span>{args.label}{args.required ? " *" : ""}</span>
      <input
        id={args.id} aria-label={args.label} type={isNumeric ? "number" : "text"}
        step={args.kind === "integer" ? "1" : isNumeric ? "any" : undefined}
        value={args.value === undefined ? "" : String(args.value)} placeholder={args.required ? "Required" : "Optional"}
        onChange={(e) => args.onChange(e.target.value)} className={INPUT_CLS}
      />
    </label>
  )
}

function renderFilterControl(
  route: ScrapeCreatorsRouteSpec,
  option: string,
  draft: ScrapeCreatorsDraft,
  onFilterChange: PlaygroundController["setScFilter"],
): ReactNode {
  const id = `sc-filter-${option}`
  const label = formatSlugLabel(option)
  const required = route.required.includes(option)
  const kind = optionKindFor(route, option)
  const value = draft.filters[option]
  if (kind === "boolean") {
    const mult = route.multipliers.find((m) => m.option === option)
    const suffix = mult ? ` (${mult.credits} cr)` : ""
    return (
      <div key={option} className="flex items-center pt-1">
        <Checkbox id={id} checked={value === true} onChange={(checked) => onFilterChange(option, checked)} label={`${label}${suffix}`} />
      </div>
    )
  }
  const base: FilterBase = { id, label, required, value, onChange: (v) => onFilterChange(option, v) }
  if (kind === "enum") return renderEnumFilter({ ...base, choices: route.enums[option] ?? [] })
  return renderInputFilter({ ...base, kind })
}

function renderCacheMaxAgeField(value: string, onChange: (v: string) => void): ReactNode {
  const options = [
    { value: "", label: "Off" },
    ...SCRAPECREATORS_CACHE_MAX_AGE_VALUES.map((age) => ({ value: age, label: age })),
  ]
  return (
    <div className="flex flex-col gap-1 text-[11px] text-[var(--muted)]">
      <label htmlFor="scrapecreators-cache-max-age">Upstream cache</label>
      <Select
        id="scrapecreators-cache-max-age"
        ariaLabel="Upstream cache max age"
        className={`${SELECT_CLS} min-w-24`}
        value={value}
        options={options}
        onValueChange={onChange}
      />
    </div>
  )
}

function renderCursorField(value: string, onChange: (v: string) => void): ReactNode {
  return (
    <label htmlFor="scrapecreators-cursor" className="flex min-w-44 flex-1 flex-col gap-1 text-[11px] text-[var(--muted)]">
      <span>Cursor</span>
      <input id="scrapecreators-cursor" aria-label="Continuation cursor" type="text" value={value} placeholder="Next page cursor" onChange={(e) => onChange(e.target.value)} className={`${INPUT_CLS} font-mono`} />
    </label>
  )
}

function renderPageField(value: string, onChange: (v: string) => void): ReactNode {
  return (
    <label htmlFor="scrapecreators-page" className="flex w-20 flex-col gap-1 text-[11px] text-[var(--muted)]">
      <span>Page</span>
      <input id="scrapecreators-page" aria-label="Result page" type="number" min={1} max={100} step={1} value={value} placeholder="1" onChange={(e) => onChange(e.target.value)} className={INPUT_CLS} />
    </label>
  )
}

function renderRouteSelectorsRow(controller: PlaygroundController, route: ScrapeCreatorsRouteSpec | null): ReactNode {
  const { scDraft: draft } = controller
  const platformOptions = platformsForMode(draft.mode).map((p) => ({ value: p, label: formatPlatformLabel(p) }))
  const resourceOptions = routesForPlatform(draft.mode, draft.platform).map((item) => ({
    value: item.resource,
    label: `${formatSlugLabel(item.resource)}${item.baseCredits > 1 ? ` (${item.baseCredits} cr)` : ""}`,
  }))
  const routingOptions = [
    { value: "require", label: "Require" },
    { value: "prefer", label: "Prefer" },
  ]
  return (
    <div className="flex flex-wrap items-end gap-x-4 gap-y-2">
      <div className="flex flex-col gap-1 text-[11px] text-[var(--muted)]">
        <label htmlFor="scrapecreators-platform">Platform</label>
        <Select id="scrapecreators-platform" ariaLabel="ScrapeCreators platform" className={`${SELECT_CLS} min-w-36`} value={draft.platform} options={platformOptions} onValueChange={controller.setScPlatform} />
      </div>
      <div className="flex flex-col gap-1 text-[11px] text-[var(--muted)]">
        <label htmlFor="scrapecreators-resource">Resource</label>
        <Select id="scrapecreators-resource" ariaLabel="ScrapeCreators resource" className={`${SELECT_CLS} min-w-44`} value={draft.resource} options={resourceOptions} onValueChange={controller.setScResource} />
      </div>
      <div className="flex flex-col gap-1 text-[11px] text-[var(--muted)]">
        <label htmlFor="scrapecreators-routing">Routing</label>
        <Select id="scrapecreators-routing" ariaLabel="ScrapeCreators routing mode" className={`${SELECT_CLS} min-w-28`} value={draft.routingMode} options={routingOptions} onValueChange={(v) => controller.setScRoutingMode(v === "prefer" ? "prefer" : "require")} />
      </div>
      <div className="pb-1">
        <Checkbox id="scrapecreators-fallback" checked={draft.allowFallback} onChange={controller.setScAllowFallback} label="Allow fallback" />
      </div>
      {route?.supportsCacheMaxAge && renderCacheMaxAgeField(draft.cacheMaxAge, controller.setScCacheMaxAge)}
      {route?.supportsCursor && renderCursorField(draft.cursor, controller.setScCursor)}
      {route?.supportsPage && renderPageField(draft.page, controller.setScPage)}
    </div>
  )
}

interface CostBarArgs {
  projectId: string
  canManageSettings: boolean
  cost: ScrapeCreatorsCostSummary
  policy: ScrapeCreatorsPolicy
  confirmed: boolean
  onConfirmChange: (checked: boolean) => void
}

function renderCostAndOptInBar({ projectId, canManageSettings, cost, policy, confirmed, onConfirmChange }: CostBarArgs): ReactNode {
  const creditsNoun = cost.maxCredits === 1 ? "credit" : "credits"
  const capNoun = policy.maxCreditsPerCall === 1 ? "credit" : "credits"
  const estText = `~${formatEstimateUsd(cost.estimatedUsd)}`
  return (
    <div data-testid="scrapecreators-cost-bar" className="flex flex-col gap-2 rounded-md border border-[var(--border-subtle)] bg-[var(--surface)] px-3 py-2">
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1 tnum">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-[var(--muted)]">Max credits before send</span>
          <span className={cost.requiresPaidOptIn ? "font-semibold text-[var(--status-warning)]" : "font-medium text-[var(--text-strong)]"}>
            {cost.maxCredits} {creditsNoun} ({estText})
          </span>
          {cost.isPaidTranscript && <Tag tone="warning">Paid AI transcript</Tag>}
          {cost.isMultiCredit && <Tag tone="warning">Multi-credit</Tag>}
        </div>
        <div className="flex flex-wrap items-center gap-3 text-[11px] text-[var(--muted)]">
          <span>Project cap: {policy.maxCreditsPerCall} {capNoun}</span>
          <span>Timeout: {Math.round(cost.timeoutMs / 1000)}s</span>
        </div>
      </div>
      {cost.policyWarnings.length > 0 && (
        <div role="status" className="space-y-0.5 text-[11px] text-[var(--status-warning)]">
          {cost.policyWarnings.map((warning) => <p key={warning} className="m-0">{warning}</p>)}
          {canManageSettings ? (
            <Link to={`/p/${projectId}/settings?tab=scrapecreators`} className="fs-link inline-block text-[11px]">
              Review Project Settings → ScrapeCreators
            </Link>
          ) : (
            <p className="m-0 text-[var(--muted)]">Ask a project admin to update Project Settings → ScrapeCreators.</p>
          )}
        </div>
      )}
      {cost.requiresPaidOptIn && (
        <div data-testid="scrapecreators-paid-opt-in" className="border-t border-[var(--hairline)] pt-2">
          <Checkbox
            id="scrapecreators-paid-opt-in" checked={confirmed} onChange={onConfirmChange}
            label={`Confirm paid operation (up to ${cost.maxCredits} ${creditsNoun}, ${estText})`}
            description="Required before dispatching multi-credit or paid-transcript ScrapeCreators calls."
          />
        </div>
      )}
    </div>
  )
}

function renderFiltersSection(
  route: ScrapeCreatorsRouteSpec | null,
  draft: ScrapeCreatorsDraft,
  onFilterChange: PlaygroundController["setScFilter"],
): ReactNode {
  if (!route) return null
  const visibleOptions = route.options.filter((opt) => !isBlockedOption(opt))
  if (visibleOptions.length === 0) return null
  const hint = route.anyOf.length > 0
    ? route.anyOf.map((group) => `Provide ${group.map(formatSlugLabel).join(" or ")}`).join(" · ")
    : null
  return (
    <div className="space-y-1.5">
      {hint && <p className="text-[11px] text-[var(--muted)]">{hint}</p>}
      <div className="grid grid-cols-1 gap-x-4 gap-y-2 sm:grid-cols-2 lg:grid-cols-3">
        {visibleOptions.map((option) => renderFilterControl(route, option, draft, onFilterChange))}
      </div>
    </div>
  )
}

/**
 * Operation-aware ScrapeCreators controls (platform, resource, routing,
 * filters, cursor/page, upstream cache_max_age, pre-dispatch max credits,
 * and deliberate paid opt-in). Rendered only when ScrapeCreators is selected.
 */
export function ScrapeCreatorsControls({ controller }: { controller: PlaygroundController }) {
  if (controller.selectedProviderId !== "scrapecreators") return null
  const route = resolveDraftRoute(controller.scDraft)
  return (
    <div data-testid="scrapecreators-controls" className="space-y-3 border-t border-[var(--hairline)] pt-3 text-[12px]">
      {renderRouteSelectorsRow(controller, route)}
      {renderFiltersSection(route, controller.scDraft, controller.setScFilter)}
      {controller.scCost.hasLongTranscriptNotice && (
        <p className="text-[11px] text-[var(--muted)]">
          Long AI transcription is blocked because its per-minute billing has no enforceable ceiling.
        </p>
      )}
      {renderCostAndOptInBar({
        projectId: controller.projectId,
        canManageSettings: controller.canManageSettings,
        cost: controller.scCost,
        policy: controller.scPolicy,
        confirmed: controller.scDraft.paidOptInConfirmed,
        onConfirmChange: controller.setScPaidOptInConfirmed,
      })}
    </div>
  )
}
