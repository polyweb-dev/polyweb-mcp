import { useCallback, useEffect, useRef } from "react"

/** Generation-guarded, in-flight-deduplicated loader for control-plane domains. */
export function useControlLoader(options: {
  canReadControls: boolean
  load: (isCurrent: () => boolean) => Promise<boolean>
  onBlocked: () => void
}): { refresh: () => Promise<void>; ensureLoaded: () => Promise<void> } {
  const { canReadControls, load, onBlocked } = options
  const generationRef = useRef(0)
  const loadedRef = useRef(false)
  const inFlightRef = useRef<Promise<void> | null>(null)
  const refs = useRef({ load, onBlocked })
  useEffect(() => { refs.current = { load, onBlocked } })

  useEffect(() => {
    if (canReadControls) return
    generationRef.current += 1
    loadedRef.current = false
    inFlightRef.current = null
  }, [canReadControls])

  const refresh = useCallback(async () => {
    if (!canReadControls) {
      loadedRef.current = false
      inFlightRef.current = null
      refs.current.onBlocked()
      return
    }
    const generation = ++generationRef.current
    const isCurrent = () => generation === generationRef.current
    const request = (async () => {
      try {
        const ok = await refs.current.load(isCurrent)
        if (isCurrent()) loadedRef.current = ok
      } finally {
        if (isCurrent()) inFlightRef.current = null
      }
    })()
    inFlightRef.current = request
    await request
  }, [canReadControls])

  const ensureLoaded = useCallback(async () => {
    if (!canReadControls) { await refresh(); return }
    if (inFlightRef.current !== null) { await inFlightRef.current; return }
    if (!loadedRef.current) await refresh()
  }, [canReadControls, refresh])

  return { refresh, ensureLoaded }
}
