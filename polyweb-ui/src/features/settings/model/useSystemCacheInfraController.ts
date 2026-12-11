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

interface BoundValue<T> {
  value: T
  /** Resource data reference active when written; automatically invalidated on reload. */
  against: CacheSystemConfigResponse | null
}

function resolveBound<T>(
  snap: BoundValue<T> | null,
  resourceData: CacheSystemConfigResponse | null,
  fallback: T
): T {
  return snap !== null && snap.against === resourceData ? snap.value : fallback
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

function hasOtherInvalidField(invalidFields: Record<string, boolean>): boolean {
  return Object.entries(invalidFields).some(([key, invalid]) => invalid && key !== "embeddingDimensions")
}

function isEmbeddingDimensionsInvalid(
  current: SystemCacheConfig | null,
  invalidFields: Record<string, boolean>
): boolean {
  return Boolean(current && current.embeddingBackend !== "none" && invalidFields.embeddingDimensions)
}

function isQdrantCollectionInvalid(current: SystemCacheConfig | null): boolean {
  return Boolean(
    current && current.backend === "qdrant" && !isValidQdrantCollection(current.qdrantCollection)
  )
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
  const qdrantCollectionInvalid = isQdrantCollectionInvalid(current)
  const embeddingDimensionsInvalid = isEmbeddingDimensionsInvalid(current, invalidFields)
  const hasValidationErrors =
    qdrantCollectionInvalid || embeddingDimensionsInvalid || hasOtherInvalidField(invalidFields)
  const formKey = `${loaded?.revision ?? "none"}:${resetGeneration}`
  return {
    isDirty,
    namespaceWarn,
    qdrantCollectionInvalid,
    embeddingDimensionsInvalid,
    hasValidationErrors,
    formKey,
  }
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
  const [savedSnapshot, setSavedSnapshot] = useState<BoundValue<CacheSystemConfigResponse> | null>(null)
  const [draftSnapshot, setDraftSnapshot] = useState<BoundValue<SystemCacheConfig> | null>(null)
  const [secretsSnapshot, setSecretsSnapshot] = useState<BoundValue<SecretDrafts> | null>(null)
  const [invalidSnapshot, setInvalidSnapshot] = useState<BoundValue<Record<string, boolean>> | null>(
    null
  )
  const [resetGeneration, setResetGeneration] = useState(0)
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [errorSnapshot, setErrorSnapshot] = useState<BoundValue<string> | null>(null)

  const resourceData = resource.status === "ready" ? resource.data : null
  const loaded = resolveBound(savedSnapshot, resourceData, resourceData)
  const draftOverride = resolveBound<SystemCacheConfig | null>(draftSnapshot, resourceData, null)
  const secrets = resolveBound(secretsSnapshot, resourceData, EMPTY_SECRET_DRAFTS)
  const invalidFields = resolveBound<Record<string, boolean>>(invalidSnapshot, resourceData, {})
  const error = resolveBound<string | null>(errorSnapshot, resourceData, null)

  const setBoundError = (msg: string | null) => {
    setErrorSnapshot(msg === null ? null : { value: msg, against: resourceData })
  }
  const probeState = useProbeRunner(setBoundError)

  const current = draftOverride ?? loaded?.config ?? null
  const flags = deriveInfraFlags({ loaded, current, secrets, invalidFields, resetGeneration })

  const setFieldValidity = useCallback(
    (fieldId: string, valid: boolean) => {
      setInvalidSnapshot((prev) => {
        const base = prev !== null && prev.against === resourceData ? prev.value : {}
        if (Boolean(base[fieldId]) === !valid) return prev
        return { value: { ...base, [fieldId]: !valid }, against: resourceData }
      })
    },
    [resourceData]
  )

  const patchConfig = (patch: Partial<SystemCacheConfig>) => {
    if (!current) return
    setNotice(null)
    setErrorSnapshot(null)
    setDraftSnapshot({ value: { ...current, ...patch }, against: resourceData })
  }

  const patchSecrets = (patch: Partial<SecretDrafts>) => {
    setNotice(null)
    setErrorSnapshot(null)
    setSecretsSnapshot({ value: { ...secrets, ...patch }, against: resourceData })
  }

  const save = async () => {
    if (saving || !loaded || !current || !flags.isDirty || flags.hasValidationErrors) return
    setSaving(true)
    setErrorSnapshot(null)
    setNotice(null)
    try {
      const updated = await updateSystemCacheConfig(buildSystemConfigUpdate(loaded, current, secrets))
      setSavedSnapshot({ value: updated, against: resourceData })
      setDraftSnapshot(null)
      setSecretsSnapshot(null)
      setInvalidSnapshot(null)
      setNotice(
        updated.namespaceResetNotice
          ? "Cache infrastructure saved. A new vector namespace is active for the updated embedding model."
          : "Cache infrastructure saved"
      )
      onSaved()
    } catch (err) {
      setErrorSnapshot({ value: saveErrorText(err), against: resourceData })
    } finally {
      setSaving(false)
    }
  }

  const reset = () => {
    setDraftSnapshot(null)
    setSecretsSnapshot(null)
    setInvalidSnapshot(null)
    setResetGeneration((prev) => prev + 1)
    setErrorSnapshot(null)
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
