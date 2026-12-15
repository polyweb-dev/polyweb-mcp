import { useCallback } from "react"
import type { ProjectSettings } from "@/domains/settings"
import { useProjectSettingsController } from "./useProjectSettingsController"
import type { ProjectSettingsController } from "./useProjectSettingsController"
import { useSerperIntentController } from "./useSerperIntentController"
import type { SerperIntentController } from "./useSerperIntentController"

export interface SettingsPageControllers {
  controller: ProjectSettingsController
  intent: SerperIntentController
  /** A copy rewrote the project settings, intent routing included. */
  onCopied: (settings: ProjectSettings, notice: string) => void
}

/**
 * The two writers of one project's settings document. Both bump the same
 * project revision, so each write path keeps the other current: routing
 * writes never go below the page's revision, a routing save refreshes a clean
 * page, and a copy reloads routing.
 */
export function useSettingsPageControllers(options: {
  accountId: string
  projectId: string
  canManageKey: boolean
}): SettingsPageControllers {
  const { accountId, projectId, canManageKey } = options
  const controller = useProjectSettingsController({ accountId, projectId })
  const { settings, changeCount, reload, replace } = controller
  const knownRevision = settings.status === "ready" ? settings.data.projectRevision : null
  const intent = useSerperIntentController({
    accountId,
    projectId,
    knownRevision,
    canManageKey,
    ...(changeCount === 0 ? { onSaved: reload } : {}),
  })
  const { reload: reloadIntent } = intent
  const onCopied = useCallback(
    (data: ProjectSettings, notice: string) => {
      replace(data, notice)
      reloadIntent()
    },
    [replace, reloadIntent]
  )
  return { controller, intent, onCopied }
}
