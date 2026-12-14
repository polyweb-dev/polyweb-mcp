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
  if (/quota|out of credits|insufficient|balance|\b402\b/i.test(error)) {
    return [{ label: "Check balances", to: QUOTAS_PATH }, { label: "Provider keys", to: PROVIDER_KEYS_PATH }]
  }
  if (/unauthori[sz]ed|invalid (api )?key|\b401\b/i.test(error)) {
    return [{ label: "Update the key", to: PROVIDER_KEYS_PATH }]
  }
  if (/rate.?limit|too many requests|\b429\b/i.test(error)) return [providers]
  return []
}
