import { useState } from "react"
import { Search } from "lucide-react"
import { filterModels } from "../model/modelFormat"
import type { DiscoveredModel } from "../model/modelsTypes"
import { DiscoveredModelCard } from "./DiscoveredModelCard"

const SEARCH_THRESHOLD = 8
const MAX_VISIBLE = 60

export interface ModelPickerListProps {
  idPrefix: string
  models: readonly DiscoveredModel[]
  value: string
  disabled?: boolean
  onSelect: (model: DiscoveredModel) => void
}

/** The discovered catalog as radio cards, with a search box once the catalog is large. */
export function ModelPickerList({ idPrefix, models, value, disabled = false, onSelect }: ModelPickerListProps) {
  const [query, setQuery] = useState("")
  const matches = filterModels(models, query), visible = matches.slice(0, MAX_VISIBLE)
  return (
    <div className="space-y-2">
      {models.length > SEARCH_THRESHOLD && (
        <div className="relative">
          <Search aria-hidden="true" className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-[var(--muted)]" />
          <input
            type="search" aria-label="Search models" placeholder={`Search ${models.length} models`} value={query} disabled={disabled}
            onChange={(event) => setQuery(event.target.value)} className="fs-input pl-8"
          />
        </div>
      )}
      <div role="radiogroup" aria-label="Models" className="max-h-[420px] space-y-1.5 overflow-y-auto pr-1">
        {visible.map((model) => (
          <DiscoveredModelCard key={model.id} name={`${idPrefix}-model`} model={model} selected={model.id === value} disabled={disabled} onSelect={onSelect} />
        ))}
      </div>
      {matches.length === 0 && <p className="text-[12px] text-[var(--muted)]">No models match “{query}”</p>}
      {matches.length > visible.length && (
        <p className="tnum text-[12px] text-[var(--muted)]">Showing {visible.length} of {matches.length}. Refine the search to see more</p>
      )}
    </div>
  )
}
