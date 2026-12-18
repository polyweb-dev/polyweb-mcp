import { Info, X } from "lucide-react"
import { Link, useSearchParams } from "react-router"
import { Button } from "@/shared/ui/button"

/** Shown once after `/system/cache` redirects here: where each former Cache setting now lives. */
export function StorageMigrationNotice({ modelsPath }: { modelsPath: string }) {
  const [params, setParams] = useSearchParams()
  if (params.get("migrated") !== "cache") return null
  const dismiss = () => setParams((prev) => { const next = new URLSearchParams(prev); next.delete("migrated"); return next }, { replace: true })
  return (
    <div role="status" aria-label="Cache settings moved" className="mb-4 flex items-start gap-3 rounded-lg border border-[var(--border-subtle)] bg-[var(--elevated)] px-4 py-3 text-[13px] text-[var(--text)]">
      <Info aria-hidden="true" className="mt-0.5 size-4 shrink-0 text-[var(--signal-ink)]" />
      <p className="min-w-0 flex-1">
        Cache settings moved. Vector store, retrieval policy, and capacity now live here in <strong className="font-medium">Storage</strong>;
        embedding and reranker models live in <Link to={modelsPath} className="font-medium text-[var(--signal-ink)] underline underline-offset-2">Models</Link>.
      </p>
      <Button type="button" variant="ghost" size="icon-sm" aria-label="Dismiss notice" onClick={dismiss}><X aria-hidden="true" /></Button>
    </div>
  )
}
