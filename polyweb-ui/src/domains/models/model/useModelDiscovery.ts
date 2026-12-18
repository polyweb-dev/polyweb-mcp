/** Live provider catalog discovery for one binding draft: debounced, abortable, stale-safe, with explicit refresh. */
import { useRef, useState } from "react"
import { errorMessage } from "@/shared/api/http"
import { isValidEndpointUrl } from "@/shared/lib/endpointUrl"
import { redactSecrets } from "@/shared/lib/redactSecrets"
import { useDebouncedValue } from "@/shared/lib/useDebouncedValue"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { useSettledRevision } from "@/shared/lib/useSettledRevision"
import { discoverModels } from "../api/modelsApi"
import { isBindingActive, presetBaseUrl, usesEndpoint, type BindingDraft } from "./bindingDraft"
import type { ActiveCapability, ModelDiscoveryResponse, ModelProviderPreset } from "./modelsTypes"

/** One discovery lifecycle: nothing to discover yet (and why), in flight, answered by the server, or failed before an answer. */
export type DiscoveryState =
  | { status: "idle"; reason: IdleReason }
  | { status: "loading" }
  | { status: "ready"; response: ModelDiscoveryResponse }
  | { status: "error"; message: string }
/** Discovery waits for a provider, or for an endpoint URL the provider has no default for. */
export type IdleReason = "provider" | "endpoint"

export interface ModelDiscovery { state: DiscoveryState; refresh: () => void }

const DEBOUNCE_MS = 350

/** Why discovery cannot run for this draft yet, or null when it can. */
function idleReason(draft: BindingDraft, baseUrl: string, preset: ModelProviderPreset | null, capability: ActiveCapability): IdleReason | null {
  if (!isBindingActive(draft) || !draft.provider_preset) return "provider"
  if (!usesEndpoint(draft.backend)) return null
  if (!isValidEndpointUrl(baseUrl)) return "endpoint"
  return baseUrl || presetBaseUrl(preset, capability) ? null : "endpoint"
}

/** A typed key never reaches the screen: scrub it from the server's message as well as from transport errors. */
const scrubResponse = (response: ModelDiscoveryResponse, key: string): ModelDiscoveryResponse =>
  response.error ? { ...response, error: redactSecrets(response.error, [key]) } : response

function toState(resource: { status: string; data?: ModelDiscoveryResponse; error?: unknown }, pending: boolean, key: string): DiscoveryState {
  if (pending || resource.status === "loading") return { status: "loading" }
  if (resource.status === "error") return { status: "error", message: redactSecrets(errorMessage(resource.error, "Could not load models from this endpoint"), [key]) }
  return resource.data ? { status: "ready", response: resource.data } : { status: "loading" }
}

interface DiscoveryOptions { capability: ActiveCapability; draft: BindingDraft; preset: ModelProviderPreset | null; projectId?: string | null }

/**
 * Discover the provider catalog whenever the provider, mode, endpoint, or typed key settles. A typed key goes out
 * inline (the scope key only counts its changes); otherwise the server uses the origin-matched stored key, so keys never cross providers.
 */
export function useModelDiscovery({ capability, draft, preset, projectId = null }: DiscoveryOptions): ModelDiscovery {
  const baseUrl = draft.base_url.trim(), liveKey = draft.clear_api_key ? "" : draft.api_key.trim()
  const current = JSON.stringify([draft.provider_preset, draft.deployment_mode, baseUrl])
  const target = useDebouncedValue(current, DEBOUNCE_MS)
  const keyRevision = useSettledRevision(liveKey, DEBOUNCE_MS)
  const [refreshCount, setRefreshCount] = useState(0)
  const refreshRef = useRef(false)
  const reason = idleReason(draft, baseUrl, preset, capability)
  const pending = target !== current || keyRevision.pending
  const enabled = reason === null && !pending
  const resource = useScopedResource({
    scopeKey: `models:discover:${projectId ?? "system"}:${capability}:${target}:k${keyRevision.revision}:r${refreshCount}`,
    enabled,
    load: (signal) => {
      const refresh = refreshRef.current
      refreshRef.current = false
      return discoverModels({
        capability, provider_preset: draft.provider_preset, deployment_mode: draft.deployment_mode, base_url: usesEndpoint(draft.backend) ? baseUrl || null : null,
        ...(liveKey ? { api_key: liveKey } : {}), ...(refresh ? { refresh: true } : {}), ...(projectId ? { project_id: projectId } : {}),
      }, signal).then(
        (response) => scrubResponse(response, liveKey),
        (err: unknown) => Promise.reject(new Error(redactSecrets(errorMessage(err, "Could not load models from this endpoint"), [liveKey]))),
      )
    },
  })
  const refresh = () => {
    if (!enabled || resource.status === "loading") return
    refreshRef.current = true
    setRefreshCount((c) => c + 1)
  }
  return { state: reason === null ? toState(resource, pending, liveKey) : { status: "idle", reason }, refresh }
}
