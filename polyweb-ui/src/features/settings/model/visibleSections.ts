import { SECTION_TITLES } from "@/domains/settings"
import type { SettingsField, SettingsSectionId } from "@/domains/settings"

export interface VisibleSettingsSection {
  /** Stable DOM / React key (used for `settings-section-${id}`). */
  id: string
  title: string
  /** Optional quiet tag shown next to the section title, e.g. `Experimental`. */
  tag?: string
  /** Optional 1-line subtitle under the section title. */
  description?: string
  /** Show every field belonging to this backend section. */
  section?: SettingsSectionId
  /** Or show only these specific catalog field IDs, in display order. */
  fieldIds?: readonly string[]
}

/**
 * The settings sections the page shows: only those dispatch applies today.
 * Unimplemented routing and execution fields stay hidden; add them back here
 * once the backend applies them. The field catalog keeps every section.
 */
export const VISIBLE_SECTIONS: readonly VisibleSettingsSection[] = [
  {
    id: "trace",
    title: SECTION_TITLES.trace,
    section: "trace",
  },
  {
    id: "search-intent-routing",
    title: "Search intent routing",
    tag: "Experimental",
    description:
      "Routes Serper.dev searches without an explicit search type to the matching Google vertical (news, images, scholar, patents, places, maps, shopping, videos) using a dedicated SystemOne model, separate from caching.",
    fieldIds: [
      "execution.serper_intent_routing_enabled",
      "execution.serper_intent_model",
      "execution.serper_intent_min_confidence",
      "execution.serper_intent_timeout_ms",
    ],
  },
]

/** Resolve the ordered fields belonging to one visible settings section. */
export function fieldsForVisibleSection(
  visible: VisibleSettingsSection,
  fields: readonly SettingsField[]
): SettingsField[] {
  if (visible.fieldIds !== undefined) {
    const byId = new Map(fields.map((field) => [field.id, field]))
    return visible.fieldIds
      .map((id) => byId.get(id))
      .filter((field): field is SettingsField => field !== undefined)
  }
  if (visible.section !== undefined) {
    return fields.filter((field) => field.section === visible.section)
  }
  return []
}
