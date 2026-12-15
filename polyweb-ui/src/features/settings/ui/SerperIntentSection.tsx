import { Switch } from "@/shared/ui/Switch"
import { Tag } from "@/shared/ui/Tag"
import type { SerperIntentController } from "../model/useSerperIntentController"
import { SerperIntentFields } from "./SerperIntentFields"
import { SerperIntentFooter } from "./SerperIntentFooter"

const HEADING_ID = "settings-section-search-intent-routing"
const NOTE_CLASS = "text-[13px] text-[var(--muted)]"
const ON_TEXT = "Searches without a search type are classified first, then sent to the matching vertical"
const OFF_TEXT = "Searches without a search type run as plain web search"

interface SerperIntentSectionProps {
  intent: SerperIntentController
  /** `settings.write`: without it every control is read-only and the footer is hidden. */
  canWrite: boolean
  /** `credentials.manage_private`: without it the vault key stays locked. */
  canManageKey: boolean
}

function renderBody({ intent, canWrite, canManageKey }: SerperIntentSectionProps) {
  const { config, form } = intent
  if (config.status === "loading") return <p role="status" className={NOTE_CLASS}>Loading search intent routing…</p>
  if (config.status === "error" || form === null) return <p role="alert" className={NOTE_CLASS}>Search intent routing could not be loaded.</p>
  const disabled = !canWrite || intent.saving
  return (
    <div className="fs-panel min-w-0">
      <div className="px-5 py-4">
        <Switch
          id="serper-intent-enabled" label="Enable search intent routing" checked={form.enabled} disabled={disabled}
          description={form.enabled ? ON_TEXT : OFF_TEXT}
          onChange={(enabled) => intent.patch({ enabled })}
        />
      </div>
      {form.enabled && (
        <div className="border-t border-[var(--hairline)] px-5 py-5">
          <SerperIntentFields
            config={config.data} form={form} errors={intent.errors} disabled={disabled} canManageKey={canManageKey}
            onPatch={intent.patch} onPreset={intent.applyPreset}
          />
        </div>
      )}
      {canWrite && <SerperIntentFooter intent={intent} />}
    </div>
  )
}

/**
 * Experimental Serper search intent routing: a dedicated SystemOne classifier
 * with its own endpoint, model, optional vault key and thresholds. It writes
 * through its own revision-bound endpoint, so it carries its own save point.
 */
export function SerperIntentSection(props: SerperIntentSectionProps) {
  return (
    <section aria-labelledby={HEADING_ID} className="min-w-0 space-y-3 pb-20">
      <div className="min-w-0">
        <div className="flex items-center gap-2">
          <h3 id={HEADING_ID} className="fs-section-title">Search intent routing</h3>
          <Tag tone="neutral">Experimental</Tag>
        </div>
        <p className="fs-section-description">
          Serper searches without an explicit search type are routed by a dedicated SystemOne model, separate from caching.
        </p>
      </div>
      {renderBody(props)}
    </section>
  )
}
