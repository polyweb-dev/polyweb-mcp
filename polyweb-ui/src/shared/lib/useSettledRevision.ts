import { useEffect, useState } from "react"

/** How many times a value has settled on something new, and whether a change is still settling. */
export interface SettledRevision { revision: number; pending: boolean }

/**
 * Count each time `value` stays unchanged for `delayMs` after a change, without exposing the value itself.
 * Lets a cache or scope key follow a secret (a typed API key) while holding only a counter.
 */
export function useSettledRevision(value: string, delayMs: number): SettledRevision {
  const [settled, setSettled] = useState({ value, revision: 0 })
  useEffect(() => {
    const timer = window.setTimeout(() => setSettled((prev) => (prev.value === value ? prev : { value, revision: prev.revision + 1 })), delayMs)
    return () => window.clearTimeout(timer)
  }, [value, delayMs])
  return { revision: settled.revision, pending: settled.value !== value }
}
