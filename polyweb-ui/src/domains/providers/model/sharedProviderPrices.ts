import { getProviderPrices, type ProviderPrice } from "../api/providerPricesApi"

/** How long one catalog read serves every row before the next mount reads again. */
export const PROVIDER_PRICES_TTL_MS = 60_000

let inFlight: Promise<ProviderPrice[]> | null = null
let cached: { data: ProviderPrice[]; at: number } | null = null

function fetchOnce(): Promise<ProviderPrice[]> {
  if (inFlight !== null) return inFlight
  const request = getProviderPrices().then(
    (data) => {
      cached = { data, at: Date.now() }
      return data
    },
  )
  inFlight = request
  const clear = () => {
    if (inFlight === request) inFlight = null
  }
  request.then(clear, clear)
  return request
}

function abortError(): DOMException {
  return new DOMException("The provider price read was aborted.", "AbortError")
}

/**
 * Read the provider price catalog once for every caller.
 *
 * Each list row asks whether its provider is free, so a page with eight rows
 * used to send eight requests, and every tab switch sent them again. Callers
 * now share one in-flight request and reuse its answer for
 * {@link PROVIDER_PRICES_TTL_MS}. A caller's abort only detaches that caller;
 * the shared request keeps going for the others. A failed read is not cached.
 */
export function loadSharedProviderPrices(signal?: AbortSignal): Promise<ProviderPrice[]> {
  if (cached !== null && Date.now() - cached.at < PROVIDER_PRICES_TTL_MS) return Promise.resolve(cached.data)
  const request = fetchOnce()
  if (signal === undefined) return request
  if (signal.aborted) return Promise.reject(abortError())
  return new Promise((resolve, reject) => {
    const onAbort = () => reject(abortError())
    signal.addEventListener("abort", onAbort, { once: true })
    request.then(
      (data) => {
        signal.removeEventListener("abort", onAbort)
        resolve(data)
      },
      (error: unknown) => {
        signal.removeEventListener("abort", onAbort)
        reject(error)
      },
    )
  })
}

/** Forget the shared answer, so tests start from an empty cache. */
export function resetSharedProviderPrices(): void {
  inFlight = null
  cached = null
}
