import type { ReactNode } from "react"
import type { KeyPool, VaultKey, VaultProject } from "@/domains/vault"

/**
 * What the project capacity dialog hands the key-and-pool flow: a provider
 * with no key yet (add a key first), or the key whose pool opens directly.
 */
export interface AddCapacityRequest {
  /** Provider to add a key for, when the project has no key for it yet. */
  provider?: string
  /** Key whose pool dialog opens directly. */
  item?: VaultKey
  /** Existing pool of that key, when the dialog edits it. */
  pool?: KeyPool
  /** The one project the new pool serves. */
  project: VaultProject
  onClose: () => void
  onSaved: () => void
}

/**
 * Composition slot for the key-and-pool flow. The Keys and pools feature owns
 * that flow, so the app shell supplies it; Project Providers never imports
 * another feature.
 */
export type RenderAddCapacity = (request: AddCapacityRequest) => ReactNode
