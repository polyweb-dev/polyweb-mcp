import { AlertCircle, Info } from "lucide-react"
import { parseCacheOnlyMissMessage } from "@/shared/lib/cacheProvenance"

export interface FetchErrorBannerProps {
  error: string
  onRetryWithFallback?: () => void
}

const ERROR_RULES: ReadonlyArray<{ pattern: RegExp; title: string; suggestion: string }> = [
  {
    pattern: /policy_denied|multi-credit|paid AI transcription|upstream freshness cache|per-call cap|Project Settings|team pool|route is temporarily suspended|credit ceiling|credit limit/i,
    title: "Blocked by Project Policy",
    suggestion: "This request was blocked by project or credential policy before calling the provider.",
  },
  {
    pattern: /bot.?blocked|blocked.*access|cloudflare|access denied|403/i,
    title: "Target Site Access Blocked",
    suggestion: "The target site (e.g., LinkedIn) restricts automated bots. Enable Chained Fallback or try an alternative provider.",
  },
  {
    pattern: /timed?\s*out|timeout/i,
    title: "Fetch Request Timed Out",
    suggestion: "The provider did not respond within the timeout window. Try again or select another provider.",
  },
  {
    pattern: /quota|out of credits|402/i,
    title: "Provider Quota Exhausted",
    suggestion: "The selected provider has no remaining credits.",
  },
]

const DEFAULT_FETCH_ERROR = {
  title: "Document Fetch Failed",
  suggestion: "The provider was unable to extract readable content from this URL.",
}

function classifyFetchError(error: string): { title: string; suggestion: string } {
  return ERROR_RULES.find((rule) => rule.pattern.test(error)) ?? DEFAULT_FETCH_ERROR
}

export function FetchErrorBanner({ error }: FetchErrorBannerProps) {
  const cacheMiss = parseCacheOnlyMissMessage(error)
  if (cacheMiss !== null) {
    return (
      <div
        role="status"
        data-testid="fetch-error-banner"
        className="flex flex-col gap-1.5 rounded-lg border border-[var(--status-warning)]/35 bg-[var(--status-warning-wash)] p-3.5 text-[13px]"
      >
        <div className="flex items-center gap-2 font-medium text-[var(--status-warning)]">
          <Info className="h-4 w-4 shrink-0" />
          <span>{cacheMiss.title}</span>
        </div>
        <p className="text-[12px] text-[var(--text)]">{cacheMiss.body}</p>
      </div>
    )
  }

  const { title, suggestion } = classifyFetchError(error)

  return (
    <div
      role="alert"
      data-testid="fetch-error-banner"
      className="flex flex-col gap-1.5 rounded-lg border border-[var(--status-danger)]/40 bg-[var(--surface)] p-3.5 text-[13px]"
    >
      <div className="flex items-center gap-2 font-medium" style={{ color: "var(--status-danger)" }}>
        <AlertCircle className="h-4 w-4 shrink-0" />
        <span>{title}</span>
      </div>
      <p className="text-[12px] text-[var(--foreground)]">{suggestion}</p>
      <p className="mt-1 font-mono text-[11px] text-[var(--muted)] break-all">{error}</p>
    </div>
  )
}
