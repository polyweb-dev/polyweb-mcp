import type { ReactNode } from "react"
import { cn } from "cn"
import { CacheTierBadge } from "./CacheTierBadge"
import { ProviderBadge } from "./ProviderBadge"
import { ResultScore } from "./ResultScore"
import type { SearchResultView } from "./searchResultView"

export interface SearchResultCardProps {
  result: SearchResultView
  selected: boolean
  onSelect: () => void
  /** Render per-card cache badge only on mixed-source responses to avoid homogeneous badge spam. */
  showCacheBadge?: boolean
  /** Fetch, external-link, or copy controls. Kept outside the selection button. */
  actions?: ReactNode
}

/**
 * One search hit: title, URL, a two-line snippet, provider identities, and the
 * recorded score. The whole text block is one selection button, so every action
 * the caller passes in `actions` stays a separate control with its own target.
 */
function providerSummary(result: SearchResultView): ReactNode {
  const first = result.providers[0]
  if (first === undefined) return null
  if (result.providers.length === 1) {
    return (
      <ProviderBadge
        providerId={first.id}
        name={first.name}
        className="text-[var(--muted)]"
        logoClassName="size-3.5"
      />
    )
  }
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5 text-[var(--text-strong)]">
      <span className="py-0.5 font-medium text-[var(--signal)]">
        {result.providers.length} engines
      </span>
      {result.providers.map((provider) => (
        <ProviderBadge
          key={provider.id}
          providerId={provider.id}
          name={provider.name}
          className="text-[var(--muted)]"
          logoClassName="size-3.5"
        />
      ))}
    </span>
  )
}

const MAX_ACCESSIBLE_TITLE_LENGTH = 160

function conciseTitleLabel(result: SearchResultView): string {
  const base = result.title.trim() || result.url.trim() || "Search result"
  return base.length > MAX_ACCESSIBLE_TITLE_LENGTH
    ? `${base.slice(0, MAX_ACCESSIBLE_TITLE_LENGTH - 1)}…`
    : base
}

export function SearchResultCard({
  result,
  selected,
  onSelect,
  showCacheBadge = false,
  actions,
}: SearchResultCardProps): ReactNode {
  const cardClass = selected
    ? "border-[var(--signal)] bg-[var(--signal-muted)]"
    : "border-[var(--border-subtle)] bg-[var(--surface)] hover:bg-[var(--elevated)]"
  const buttonTitle = result.title.trim() || result.url.trim() || "Search result"
  const accessibleName = buttonTitle.length > MAX_ACCESSIBLE_TITLE_LENGTH ? conciseTitleLabel(result) : undefined
  return (
    <article className={cn("relative isolate flex min-w-0 items-start gap-3 rounded-lg border p-3.5 transition-colors", cardClass)}>
      <div className="min-w-0 flex-1">
        <h4 className="text-[14px] font-medium text-[var(--text-strong)] [overflow-wrap:anywhere]">
          <button
            type="button"
            aria-pressed={selected}
            aria-label={accessibleName}
            onClick={onSelect}
            className="cursor-pointer text-left after:absolute after:inset-0 after:content-[''] focus-visible:rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]"
          >
            {buttonTitle}
          </button>
        </h4>
        <p className="mono truncate text-[12px] text-[var(--muted)]">{result.url}</p>
        <p className="mt-1 line-clamp-2 text-[13px] leading-relaxed text-[var(--text)]">
          {result.snippet}
        </p>
        <div className="flex flex-wrap items-center gap-3 pt-1 text-[12px] text-[var(--muted)]">
          {providerSummary(result)}
          <ResultScore score={result.score} />
          {result.publishedDate !== undefined && (
            <span className="tnum">{result.publishedDate}</span>
          )}
          {showCacheBadge && result.cache !== undefined && (
            <CacheTierBadge tier={result.cache.tier} />
          )}
        </div>
      </div>

      {actions !== undefined && (
        <div className="relative z-10 flex shrink-0 items-center gap-1">{actions}</div>
      )}
    </article>
  )
}
