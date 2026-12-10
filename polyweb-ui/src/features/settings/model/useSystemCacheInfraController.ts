import { useState } from "react"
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
  willResetVectorNamespace,
} from "./systemCacheForm"
import type { SecretDrafts } from "./systemCacheForm"

function hasSecretChanges(secrets: SecretDrafts): boolean {
  return Object.values(secrets).some(Boolean)
}

function isConfigDirty(
  loaded: CacheSystemConfigResponse | null,
  current: SystemCacheConfig | null,
  secrets: SecretDrafts
): boolean {
  if (!loaded || !current) return false
  return JSON.stringify(loaded.config) !== JSON.stringify(current) || hasSecretChanges(secrets)
}

function hasNamespaceChange(
  loaded: CacheSystemConfigResponse | null,
  current: SystemCacheConfig | null
): boolean {
  return Boolean(loaded && current && willResetVectorNamespace(loaded.config, current))
}

function saveErrorText(err: unknown): string {
  if (isConflict(err)) {
    return "Cache infrastructure changed in another session. Reload to get the latest revision."
  }
  if (isForbidden(err)) {
    return "System admin permission is required to edit cache infrastructure."
  }
  return "Could not save cache infrastructure settings."
}

/**
 * State controller for the system cache infrastructure section: draft edits,
 * write-only vault secret slots, live endpoint connection probes, and saving.
 */
export function useSystemCacheInfraController(options: {
  resource: ScopedResourceState<CacheSystemConfigResponse>
  onSaved: () => void
}) {
  const { resource, onSaved } = options
  const [savedOverride, setSavedOverride] = useState<CacheSystemConfigResponse | null>(null)
  const [draftOverride, setDraftOverride] = useState<SystemCacheConfig | null>(null)
  const [secrets, setSecrets] = useState<SecretDrafts>(EMPTY_SECRET_DRAFTS)
  const [saving, setSaving] = useState(false)
  const [testingTarget, setTestingTarget] = useState<CacheTestTarget | null>(null)
  const [probes, setProbes] = useState<Partial<Record<CacheTestTarget, CacheConnectionTestResult>>>({})
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const loaded = savedOverride ?? (resource.status === "ready" ? resource.data : null)
  const current = draftOverride ?? loaded?.config ?? null
  const isDirty = isConfigDirty(loaded, current, secrets)
  const namespaceWarn = hasNamespaceChange(loaded, current)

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

  const runProbe = async (target: CacheTestTarget) => {
    if (!current) return
    setTestingTarget(target)
    setError(null)
    try {
      const result = await testCacheConnection(buildConnectionTestRequest(target, current, secrets))
      setProbes((prev) => ({ ...prev, [target]: result }))
    } catch {
      setError(`Could not run ${target} connection test.`)
    } finally {
      setTestingTarget(null)
    }
  }

  const save = async () => {
    if (!loaded || !current || !isDirty) return
    setSaving(true)
    setError(null)
    setNotice(null)
    try {
      const updated = await updateSystemCacheConfig(buildSystemConfigUpdate(loaded, current, secrets))
      setSavedOverride(updated)
      setDraftOverride(null)
      setSecrets(EMPTY_SECRET_DRAFTS)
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
    setError(null)
    setNotice(null)
  }

  return {
    loaded,
    current,
    secrets,
    isDirty,
    namespaceWarn,
    saving,
    testingTarget,
    probes,
    notice,
    error,
    patchConfig,
    patchSecrets,
    runProbe,
    save,
    reset,
  }
}
