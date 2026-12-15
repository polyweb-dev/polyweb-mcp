import { useContext, useRef, useState } from "react"
import type { ProjectPool } from "@/domains/projects"
import { providerTypeName } from "@/domains/providers"
import { updateKeyPool } from "@/domains/vault"
import type { PoolOperation } from "@/domains/vault"
import { NotificationsContext } from "@/shared/notifications/context"

const OPERATION_LABEL: Record<PoolOperation, string> = { search: "Search", fetch: "Fetch" }
const UNDO_FAILED = "The change could not be undone. Check the provider's Search and Fetch switches"

/**
 * Turns search or fetch on or off for one key of the project. A change saves
 * at once; turning one off offers Undo in the toast, which saves the old
 * operations back. A key keeps at least one operation.
 *
 * A newer change to the same key closes its older Undo toast, so Undo can
 * never write back a state from before that change. Undo can be pressed after
 * leaving the page, so its failure is a toast, not an inline error. Editing
 * the pool closes its Undo too (`closeUndo`). Removing it calls `retire`,
 * which also keeps a turn-off still in flight from opening a new Undo.
 */
export function usePoolOperation(reload: () => void) {
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const notifications = useContext(NotificationsContext)
  const undoToasts = useRef(new Map<string, string>())
  const inFlight = useRef(false)
  const retired = useRef(new Set<string>())

  const closeUndo = (poolId: string) => {
    const toastId = undoToasts.current.get(poolId)
    if (toastId === undefined) return
    undoToasts.current.delete(poolId)
    notifications?.dismissToast(toastId)
  }
  const retire = (poolId: string) => {
    retired.current.add(poolId)
    closeUndo(poolId)
  }
  const write = async (pool: ProjectPool, operations: PoolOperation[]): Promise<boolean> => {
    if (inFlight.current) return false
    inFlight.current = true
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
      inFlight.current = false
      setPending(false)
    }
  }
  const undo = async (pool: ProjectPool, operations: PoolOperation[]) => {
    try {
      await updateKeyPool(pool.pool_id, { operations })
      reload()
    } catch {
      notifications?.showToast(UNDO_FAILED, "error")
    }
  }
  const turnOff = async (pool: ProjectPool, operation: PoolOperation) => {
    const before = [...pool.operations]
    if (!(await write(pool, before.filter((entry) => entry !== operation)))) return
    if (retired.current.has(pool.pool_id)) return
    const toastId = notifications?.showToast(`${OPERATION_LABEL[operation]} turned off for ${providerTypeName(pool.provider_type)}`, "success", {
      action: {
        label: "Undo",
        onAction: () => {
          undoToasts.current.delete(pool.pool_id)
          void undo(pool, before)
        },
      },
    })
    if (typeof toastId === "string") undoToasts.current.set(pool.pool_id, toastId)
  }
  const toggle = (pool: ProjectPool, operation: PoolOperation, enabled: boolean) => {
    setError(null)
    if (!enabled && pool.operations.length <= 1) {
      setError("A key must allow search or fetch. Remove it from the project instead")
      return
    }
    // A dropped toggle (another write in flight) leaves the live Undo alone.
    if (inFlight.current) return
    retired.current.delete(pool.pool_id)
    closeUndo(pool.pool_id)
    if (!enabled) void turnOff(pool, operation)
    else void write(pool, [...pool.operations, operation])
  }
  return { pending, error, toggle, closeUndo, retire }
}
