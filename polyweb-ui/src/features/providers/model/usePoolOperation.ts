import { useContext, useState } from "react"
import type { ProjectPool } from "@/domains/projects"
import { providerTypeName } from "@/domains/providers"
import { updateKeyPool } from "@/domains/vault"
import type { PoolOperation } from "@/domains/vault"
import { NotificationsContext } from "@/shared/notifications/context"

const OPERATION_LABEL: Record<PoolOperation, string> = { search: "Search", fetch: "Fetch" }

/**
 * Turns search or fetch on or off for one key of the project. A change saves
 * at once; turning one off offers Undo in the toast, which saves the old
 * operations back. A key keeps at least one operation.
 */
export function usePoolOperation(reload: () => void) {
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const notifications = useContext(NotificationsContext)

  const write = async (pool: ProjectPool, operations: PoolOperation[]): Promise<boolean> => {
    setPending(true)
    setError(null)
    try {
      await updateKeyPool(pool.pool_id, { operations })
      reload()
      return true
    } catch {
      setError("The change did not save. Try again")
      return false
    } finally {
      setPending(false)
    }
  }
  const turnOff = async (pool: ProjectPool, operation: PoolOperation) => {
    const before = [...pool.operations]
    if (!(await write(pool, before.filter((entry) => entry !== operation)))) return
    notifications?.showToast(`${OPERATION_LABEL[operation]} turned off for ${providerTypeName(pool.provider_type)}`, "success", {
      action: { label: "Undo", onAction: () => void write(pool, before) },
    })
  }
  const toggle = (pool: ProjectPool, operation: PoolOperation, enabled: boolean) => {
    setError(null)
    if (!enabled && pool.operations.length <= 1) setError("A key must allow search or fetch. Remove it from the project instead")
    else if (!enabled) void turnOff(pool, operation)
    else void write(pool, [...pool.operations, operation])
  }
  return { pending, error, toggle }
}
