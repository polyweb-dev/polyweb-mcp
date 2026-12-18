/** Live provider catalog discovery for one binding draft: debounced, abortable, stale-safe, with explicit refresh. */
import { useRef } from "react"
import { errorMessage } from "@/shared/api/http"
import { useDebouncedValue } from "@/shared/lib/useDebouncedValue"
import { useScopedResource } from "@/shared/lib/useScopedResource"
import { discoverModels } from "../api/modelsApi"
import { isBindingActive, isValidEndpointUrl, usesEndpoint, type BindingDraft } from "./bindingDraft"
import type { ActiveCapability, ModelDiscoveryResponse } from "./modelsTypes"

/** One discovery lifecycle: nothing to discover, in flight, answered by the server, or failed before an answer. */
export type DiscoveryState =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "ready"; response: ModelDiscoveryResponse }
  | { status: "error"; message: string }

export interface ModelDiscovery { state: DiscoveryState; refresh: () => void }

const DEBOUNCE_MS = 350

function canDiscover(draft: BindingDraft, baseUrl: string): boolean {
  if (!isBindingActive(draft) || !draft.provider_preset) return false
  return !usesEndpoint(draft.backend) || isValidEndpointUrl(baseUrl)
}

function toState(resource: { status: string; data?: ModelDiscoveryResponse; error?: unknown }, pending: boolean): DiscoveryState {
  if (pending || resource.status === "loading") return { status: "loading" }
  if (resource.status === "error") return { status: "error", message: errorMessage(resource.error, "Could not load models from this endpoint") }
  return resource.data ? { status: "ready", response: resource.data } : { status: "loading" }
}

/**
 * Discover the provider catalog whenever the provider, mode, or endpoint settles. A typed key goes out
 * inline; otherwise the server uses the origin-matched stored key, so keys never cross providers.
 */
export function useModelDiscovery(opts: { capability: ActiveCapability; draft: BindingDraft; projectId?: string | null }): ModelDiscovery {
  const { capability, draft, projectId = null } = opts
  const baseUrl = draft.base_url.trim()
  const current = JSON.stringify([draft.provider_preset, draft.deployment_mode, baseUrl])
  // The scope key follows the settled target; the load reads the live draft, which equals it once settled.
  const target = useDebouncedValue(current, DEBOUNCE_MS)
  const refreshRef = useRef(false)
  const enabled = canDiscover(draft, baseUrl)
  const resource = useScopedResource({
    scopeKey: `models:discover:${projectId ?? "system"}:${capability}:${target}`,
    enabled,
    load: (signal) => {
      const refresh = refreshRef.current, key = draft.api_key.trim()
      refreshRef.current = false
      return discoverModels({
        capability, provider_preset: draft.provider_preset, deployment_mode: draft.deployment_mode, base_url: usesEndpoint(draft.backend) ? baseUrl || null : null,
        ...(key && !draft.clear_api_key ? { api_key: key } : {}), ...(refresh ? { refresh: true } : {}), ...(projectId ? { project_id: projectId } : {}),
      }, signal)
    },
  })
  const pending = target !== current
  const refresh = () => { refreshRef.current = true; void resource.reload() }
  return { state: enabled ? toState(resource, pending) : { status: "idle" }, refresh }
}
