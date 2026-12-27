import { useEffect, useMemo } from "react"
import { toBackendId, useProvidersOptional } from "@/domains/providers"

/** Globally disabled backend provider IDs from the Provider catalog, when readable. */
export function useCatalogDisabledProviders() {
  const catalog = useProvidersOptional()
  const ensureLoaded = catalog?.ensureProvidersLoaded
  useEffect(() => {
    void ensureLoaded?.()
  }, [ensureLoaded])
  const disabledProviders = useMemo(() => {
    const set = new Set<string>()
    for (const provider of catalog?.providers ?? []) {
      if (!provider.globalEnabled) set.add(toBackendId(provider.id))
    }
    return set
  }, [catalog?.providers])
  return {
    disabledProviders,
    canEditSystem: catalog?.canEditControls ?? false,
  }
}
