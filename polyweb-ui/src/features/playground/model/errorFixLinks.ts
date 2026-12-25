import { hasPermission, PROJECT_PERMISSIONS, SYSTEM_PERMISSIONS } from "@/domains/projects"
import type { PermissionAccess } from "@/domains/projects"

/** One next step offered under a failed call. */
export interface FixLink {
  label: string
  to: string
}

const QUOTAS_PATH = "/system/quotas"
const PROVIDER_KEYS_PATH = "/account/keys"

/**
 * Next steps for a failed search or fetch, read from its message: an empty
 * balance points at balances and keys, a refused key at the keys, a rate
 * limit at the provider order. An error that names none of them gets none.
 */
export function errorFixLinks(error: string, projectId: string): FixLink[] {
  const providers = { label: "Review providers", to: `/p/${projectId}/providers` }
  const settings = { label: "Project settings", to: `/p/${projectId}/settings?tab=scrapecreators` }
  if (/team pool/i.test(error)) {
    return [{ label: "Provider keys", to: PROVIDER_KEYS_PATH }]
  }
  if (/Project Settings|multi-credit|paid AI transcription|upstream freshness cache|per-call cap|policy_denied/i.test(error)) {
    return [settings]
  }
  if (/quota|credits?\b|insufficient|balance|exhausted|spend cap|\b402\b/i.test(error)) {
    return [{ label: "Check balances", to: QUOTAS_PATH }, { label: "Provider keys", to: PROVIDER_KEYS_PATH }]
  }
  if (/unauthori[sz]ed|invalid (api )?key|\b401\b/i.test(error)) {
    return [{ label: "Update the key", to: PROVIDER_KEYS_PATH }]
  }
  if (/rate.?limit|usage limit|too many requests|\b429\b/i.test(error)) return [providers]
  return []
}

/** Who may open each fix link's page: the same permissions its route gate checks. */
const SYSTEM_LINK_PERMISSIONS: Readonly<Record<string, readonly string[]>> = {
  [QUOTAS_PATH]: [SYSTEM_PERMISSIONS.settingsRead],
  [PROVIDER_KEYS_PATH]: [SYSTEM_PERMISSIONS.vaultManage],
}

/**
 * Whether the caller can open a fix link's page. A link they cannot open
 * would bounce them out of the Playground, so it is left out instead.
 */
export function canOpenFixLink(
  link: FixLink,
  access: { system: PermissionAccess | null | undefined; project: PermissionAccess | null | undefined }
): boolean {
  const system = SYSTEM_LINK_PERMISSIONS[link.to]
  if (system !== undefined) return system.some((permission) => hasPermission(access.system, permission))
  if (link.to.endsWith("/providers")) return hasPermission(access.project, PROJECT_PERMISSIONS.providersRead)
  if (link.to.includes("/settings")) return hasPermission(access.project, PROJECT_PERMISSIONS.settingsWrite)
  return true
}
