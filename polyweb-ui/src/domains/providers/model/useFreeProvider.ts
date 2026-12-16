import { toBackendId } from "../api/idMapping"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { loadSharedProviderPrices } from "./sharedProviderPrices"

/**
 * Use the same catalog prices as System Providers; unknown prices are not free.
 * Every row shares one catalog read (see `loadSharedProviderPrices`).
 */
export function useFreeProvider(provider: string): boolean {
  const prices = useScopedResource({ scopeKey: "provider-prices", load: loadSharedProviderPrices })
  return prices.status === "ready" && (prices.data.find((entry) => entry.providerType === toBackendId(provider))?.free ?? false)
}
