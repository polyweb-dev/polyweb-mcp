import { useCallback, useRef, useState } from "react"
import { testCacheConnection, updateSystemCacheConfig } from "@/domains/cache"
import type {
  CacheConnectionTestResult,
  CacheSystemConfigResponse,
  CacheTestTarget,
  SystemCacheConfig,
} from "@/domains/cache"
import { isConflict, isForbidden } from "@/shared/api/conflict"
import type { ScopedResourceState } from "@/shared/lib/useScopedResource"
import {
  buildConnectionTestRequest,
  buildSystemConfigUpdate,
  EMPTY_SECRET_DRAFTS,
  isValidQdrantCollection,
  willResetVectorNamespace,
} from "./systemCacheForm"
import type { SecretDrafts } from "./systemCacheForm"

interface SavedSnapshot {
  data: CacheSystemConfigResponse
  /** Resource data reference active at save time; invalidated on any reload. */
  against: CacheSystemConfigResponse | null
}

function isConfigDirty(
  loaded: CacheSystemConfigResponse | null,
  current: SystemCacheConfig | null,
  secrets: SecretDrafts
): boolean {
  if (!loaded || !current) return false
  return (
    JSON.stringify(loaded.config) !== JSON.stringify(current) ||
    Object.values(secrets).some(Boolean)
  )
}

function saveErrorText(err: unknown): string {
  if (isConflict(err)) {
    return "Cache infrastructure changed in another session. Click Refresh to load the latest revision."
  }
  if (isForbidden(err)) {
    return "System admin permission is required to edit cache infrastructure."
  }
  return "Could not save cache infrastructure settings."
}

function deriveInfraFlags(options: {
  loaded: CacheSystemConfigResponse | null
  current: SystemCacheConfig | null
  secrets: SecretDrafts
  invalidFields: Record<string, boolean>
  resetGeneration: number
}) {
  const { loaded, current, secrets, invalidFields, resetGeneration } = options
  const isDirty = isConfigDirty(loaded, current, secrets)
  const namespaceWarn = Boolean(loaded && current && willResetVectorNamespace(loaded.config, current))
  const qdrantCollectionInvalid = Boolean(
    current && current.backend === "qdrant" && !isValidQdrantCollection(current.qdrantCollection)
  )
  const hasValidationErrors =
    qdrantCollectionInvalid || Object.values(invalidFields).some(Boolean)
  const formKey = `${loaded?.revision ?? "none"}:${resetGeneration}`
  return { isDirty, namespaceWarn, qdrantCollectionInvalid, hasValidationErrors, formKey }
}

function useProbeRunner(onError: (msg: string | null) => void) {
  const [testingTargets, setTestingTargets] = useState<ReadonlySet<CacheTestTarget>>(() => new Set())
  const [probes, setProbes] = useState<Partial<Record<CacheTestTarget, CacheConnectionTestResult>>>({})
  const seqRef = useRef<Partial<Record<CacheTestTarget, number>>>({})

  const runProbe = async (
    target: CacheTestTarget,
    current: SystemCacheConfig | null,
    secrets: SecretDrafts
  ) => {
    if (!current) return
    const seq = (seqRef.current[target] ?? 0) + 1
    seqRef.current[target] = seq
    setTestingTargets((prev) => new Set(prev).add(target))
    onError(null)
    try {
      const result = await testCacheConnection(buildConnectionTestRequest(target, current, secrets))
      if (seqRef.current[target] === seq) setProbes((prev) => ({ ...prev, [target]: result }))
    } catch {
      if (seqRef.current[target] === seq) onError(`Could not run ${target} connection test.`)
    } finally {
      if (seqRef.current[target] === seq) {
        setTestingTargets((prev) => {
          const next = new Set(prev)
          next.delete(target)
          return next
        })
      }
    }
  }

  return { testingTargets, probes, runProbe }
}

/**
 * State controller for system cache infrastructure: validated draft edits,
 * write-only vault key slots, concurrent per-target probes, and CAS saving.
 */
export function useSystemCacheInfraController(options: {
  resource: ScopedResourceState<CacheSystemConfigResponse>
  onSaved: () => void
}) {
  const { resource, onSaved } = options
  const [savedSnapshot, setSavedSnapshot] = useState<SavedSnapshot | null>(null)
  const [draftOverride, setDraftOverride] = useState<SystemCacheConfig | null>(null)
  const [secrets, setSecrets] = useState<SecretDrafts>(EMPTY_SECRET_DRAFTS)
  const [invalidFields, setInvalidFields] = useState<Record<string, boolean>>({})
  const [resetGeneration, setResetGeneration] = useState(0)
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const probeState = useProbeRunner(setError)

  const resourceData = resource.status === "ready" ? resource.data : null
  const loaded =
    savedSnapshot !== null && savedSnapshot.against === resourceData
      ? savedSnapshot.data
      : resourceData
  const current = draftOverride ?? loaded?.config ?? null
  const flags = deriveInfraFlags({ loaded, current, secrets, invalidFields, resetGeneration })

  const setFieldValidity = useCallback((fieldId: string, valid: boolean) => {
    setInvalidFields((prev) =>
      Boolean(prev[fieldId]) === !valid ? prev : { ...prev, [fieldId]: !valid }
    )
  }, [])

  const patchConfig = (patch: Partial<SystemCacheConfig>) => {
    if (!current) return
    setNotice(null)
    setError(null)
    setDraftOverride({ ...current, ...patch })
  }

  const patchSecrets = (patch: Partial<SecretDrafts>) => {
    setNotice(null)
    setError(null)
    setSecrets((prev) => ({ ...prev, ...patch }))
  }

  const save = async () => {
    if (saving || !loaded || !current || !flags.isDirty || flags.hasValidationErrors) return
    setSaving(true)
    setError(null)
    setNotice(null)
    try {
      const updated = await updateSystemCacheConfig(buildSystemConfigUpdate(loaded, current, secrets))
      setSavedSnapshot({ data: updated, against: resourceData })
      setDraftOverride(null)
      setSecrets(EMPTY_SECRET_DRAFTS)
      setInvalidFields({})
      setNotice(
        updated.namespaceResetNotice
          ? "Cache infrastructure saved. A new vector namespace is active for the updated embedding model."
          : "Cache infrastructure saved"
      )
      onSaved()
    } catch (err) {
      setError(saveErrorText(err))
    } finally {
      setSaving(false)
    }
  }

  const reset = () => {
    setDraftOverride(null)
    setSecrets(EMPTY_SECRET_DRAFTS)
    setInvalidFields({})
    setResetGeneration((prev) => prev + 1)
    setError(null)
    setNotice(null)
  }

  return {
    loaded,
    current,
    secrets,
    ...flags,
    saving,
    testingTargets: probeState.testingTargets,
    probes: probeState.probes,
    notice,
    error,
    setFieldValidity,
    patchConfig,
    patchSecrets,
    runProbe: (target: CacheTestTarget) => probeState.runProbe(target, current, secrets),
    save,
    reset,
  }
}
