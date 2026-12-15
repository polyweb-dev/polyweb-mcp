import type { SettingsField } from "@/domains/settings"
import { Tag } from "@/shared/ui/Tag"
import type { ProjectSettingsController } from "../model/useProjectSettingsController"
import { fieldsForVisibleSection } from "../model/visibleSections"
import type { VisibleSettingsSection } from "../model/visibleSections"
import { SettingsFieldRow } from "./SettingsFieldRow"

interface SettingsSectionProps {
  section: VisibleSettingsSection
  fields: readonly SettingsField[]
  editable: boolean
  controller: ProjectSettingsController
}

/** One settings section: its title, optional tag and subtitle, then one full-width panel of field rows. */
export function SettingsSection(props: SettingsSectionProps) {
  const { section, fields, editable, controller } = props
  const rows = fieldsForVisibleSection(section, fields)
  if (rows.length === 0) return null
  const headingId = `settings-section-${section.id}`
  return (
    <section aria-labelledby={headingId} className="space-y-3">
      <div className="min-w-0">
        <div className="flex items-center gap-2">
          <h3 id={headingId} className="fs-section-title">
            {section.title}
          </h3>
          {section.tag !== undefined && <Tag tone="neutral">{section.tag}</Tag>}
        </div>
        {section.description !== undefined && (
          <p className="fs-section-description">{section.description}</p>
        )}
      </div>
      <div className="fs-panel divide-y divide-[var(--hairline)]">
        {rows.map((field) => (
          <SettingsFieldRow
            key={field.id}
            field={field}
            draft={controller.draft}
            editable={editable}
            pending={controller.pending}
            generation={controller.generation}
            onChange={controller.setValue}
            onInherit={controller.inherit}
            onValidity={controller.setValidity}
          />
        ))}
      </div>
    </section>
  )
}
