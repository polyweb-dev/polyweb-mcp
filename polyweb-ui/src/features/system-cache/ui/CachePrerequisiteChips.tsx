import { AlertTriangle } from "lucide-react"
import { Link } from "react-router"
import type { SystemCacheConfig } from "@/domains/cache"
import { Tag } from "@/shared/ui/Tag"
import { cachePrerequisites, needsEmbedding } from "../model/cachePrerequisites"

const LINK_CLASS = "rounded-[4px] outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]"

/** Live status of what the retrieval strategy depends on; model chips deep-link to `/system/models`. */
export function CachePrerequisiteChips({ config, modelsPath }: { config: SystemCacheConfig; modelsPath: string }) {
  return (
    <div className="space-y-3">
      <ul aria-label="Retrieval prerequisites" className="flex flex-wrap gap-2">
        {cachePrerequisites(config).map((item) => (
          <li key={item.id} className="flex items-center gap-2 rounded-md border border-[var(--hairline)] px-2.5 py-1.5 text-[12px]">
            <span className="text-[var(--muted)]">{item.label}</span>
            {item.linksToModels
              ? <Link to={modelsPath} aria-label={`${item.label}: ${item.status}. Open Models`} className={LINK_CLASS}><Tag tone={item.tone}>{item.status}</Tag></Link>
              : <Tag tone={item.tone}>{item.status}</Tag>}
          </li>
        ))}
      </ul>
      {needsEmbedding(config) && (
        <div role="status" className="flex items-start gap-2 rounded-md border border-[color-mix(in_srgb,var(--status-warning)_40%,transparent)] bg-[var(--surface)] px-3 py-2 text-[12px] text-[var(--status-warning)]">
          <AlertTriangle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
          <span>Dense and hybrid retrieval need an embedding model. <Link to={modelsPath} className="font-medium underline underline-offset-2">Configure one in Models</Link></span>
        </div>
      )}
    </div>
  )
}
