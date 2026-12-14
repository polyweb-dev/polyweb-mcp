import { supportsOAuth } from "@/domains/providers"
import { keyServesCalls } from "@/domains/vault"
import type { KeyPool, VaultKey, VaultProject } from "@/domains/vault"
import { ExistingKeyCapacityDialog } from "./ExistingKeyCapacityDialog"
import { NewKeyCapacityDialog } from "./NewKeyCapacityDialog"
import { PoolCapacityDialog } from "./PoolCapacityDialog"

/**
 * Add capacity to a project. With an existing key this is the pool form; with no key yet the same
 * single form also takes the new key, so the key, the limits and the budget are set in one dialog.
 * Parallel's balance connection is offered in both cases while it is not connected.
 */
export function AddCapacityDialog({ item, provider, pool, projects, project, onClose, onSaved }: {
  item?: VaultKey
  provider?: string
  pool?: KeyPool
  projects: readonly VaultProject[]
  project?: VaultProject
  onClose: () => void
  onSaved: () => void
}) {
  if (item && !pool && supportsOAuth(item.provider_type) && keyServesCalls(item)) {
    return <ExistingKeyCapacityDialog item={item} projects={projects} project={project} onClose={onClose} onSaved={onSaved} />
  }
  if (item) return <PoolCapacityDialog item={item} pool={pool} projects={projects} project={project} onClose={onClose} onSaved={() => onSaved()} />
  if (!provider) return null
  return <NewKeyCapacityDialog provider={provider} projects={projects} project={project} onClose={onClose} onSaved={onSaved} />
}
