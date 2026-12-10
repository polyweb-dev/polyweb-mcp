import type {
  CacheConnectionTestResult,
  ClassifierBackendKind,
  SystemCacheConfig,
} from "@/domains/cache"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { Select } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"
import {
  BYTES_PER_MIB,
  CLASSIFIER_BACKEND_OPTIONS,
  INFRA_BOUNDS,
} from "../../model/systemCacheForm"
import type { SecretDrafts } from "../../model/systemCacheForm"
import { NumberSettingControl } from "../NumberSettingControl"
import { SystemCacheSecretSlot } from "./SystemCacheSecretSlot"
import { SystemCacheTestBadge } from "./SystemCacheTestBadge"
import { SystemOneTester } from "./SystemOneTester"

export interface SystemCacheClassifierAndBudgetsCardProps {
  config: SystemCacheConfig
  secrets: SecretDrafts
  formKey: string
  classifierConfigured: boolean
  editable: boolean
  testingClassifier: boolean
  classifierProbe?: CacheConnectionTestResult
  onPatch: (patch: Partial<SystemCacheConfig>) => void
  onSecretPatch: (patch: Partial<SecretDrafts>) => void
  onFieldValidity: (fieldId: string, valid: boolean) => void
  onTestClassifier: () => void
}

function capacityBudgetsCard(props: SystemCacheClassifierAndBudgetsCardProps) {
  const { config, formKey, editable, onPatch, onFieldValidity } = props
  const maxCacheMb = Math.max(1, Math.round(config.maxCacheBytes / BYTES_PER_MIB))
  return (
    <div className="fs-panel space-y-4 p-4">
      <div className="border-b border-[var(--hairline)] pb-3">
        <h4 className="text-[13px] font-medium text-[var(--text-strong)]">
          Capacity, eviction, and timeout budgets
        </h4>
        <p className="text-[12px] text-[var(--muted)]">
          Hard storage ceilings and fail-open lookup timeout (exact/URL pass-through stays under 30 ms while tolerating remote model calls).
        </p>
      </div>
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-4">
        <Field id="cache-max-mb" label="Max cache size (MiB)">
          <NumberSettingControl
            key={`maxMb:${formKey}`}
            id="cache-max-mb"
            label="Max cache size (MiB)"
            value={maxCacheMb}
            bounds={INFRA_BOUNDS.maxCacheMb}
            disabled={!editable}
            onChange={(mb) => onPatch({ maxCacheBytes: mb * BYTES_PER_MIB })}
            onValidity={(valid) => onFieldValidity("maxCacheBytes", valid)}
          />
        </Field>
        <Field id="cache-max-entries" label="Max cached entries">
          <NumberSettingControl
            key={`maxEntries:${formKey}`}
            id="cache-max-entries"
            label="Max cached entries"
            value={config.maxEntries}
            bounds={INFRA_BOUNDS.maxEntries}
            disabled={!editable}
            onChange={(maxEntries) => onPatch({ maxEntries })}
            onValidity={(valid) => onFieldValidity("maxEntries", valid)}
          />
        </Field>
        <Field id="cache-lookup-timeout" label="Lookup timeout (ms)">
          <NumberSettingControl
            key={`timeout:${formKey}`}
            id="cache-lookup-timeout"
            label="Lookup timeout (ms)"
            value={config.lookupTimeoutMs}
            bounds={INFRA_BOUNDS.lookupTimeoutMs}
            disabled={!editable}
            onChange={(lookupTimeoutMs) => onPatch({ lookupTimeoutMs })}
            onValidity={(valid) => onFieldValidity("lookupTimeoutMs", valid)}
          />
        </Field>
        <Field id="cache-cleanup-interval" label="Cleanup interval (sec)">
          <NumberSettingControl
            key={`cleanup:${formKey}`}
            id="cache-cleanup-interval"
            label="Cleanup interval (sec)"
            value={config.cleanupIntervalSeconds}
            bounds={INFRA_BOUNDS.cleanupIntervalSeconds}
            disabled={!editable}
            onChange={(cleanupIntervalSeconds) => onPatch({ cleanupIntervalSeconds })}
            onValidity={(valid) => onFieldValidity("cleanupIntervalSeconds", valid)}
          />
        </Field>
      </div>
    </div>
  )
}

/**
 * Volatility classifier (SystemOne mock / HTTP endpoint / heuristic) + capacity
 * and latency budget controls using validated NumberSettingControl inputs.
 */
export function SystemCacheClassifierAndBudgetsCard(
  props: SystemCacheClassifierAndBudgetsCardProps
) {
  const {
    config,
    secrets,
    classifierConfigured,
    editable,
    testingClassifier,
    classifierProbe,
    onPatch,
    onSecretPatch,
    onTestClassifier,
  } = props
  const showHttp = config.classifierBackend === "systemone_http"

  return (
    <div className="space-y-4">
      <div className="fs-panel space-y-4 p-4">
        <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--hairline)] pb-3">
          <div>
            <h4 className="text-[13px] font-medium text-[var(--text-strong)]">
              Query volatility classifier (SystemOne)
            </h4>
            <p className="text-[12px] text-[var(--muted)]">
              Assigns evergreen, semi-static, dynamic, or realtime persistence policies to each cached query.
            </p>
          </div>
          {editable && (
            <Button type="button" size="sm" variant="outline" disabled={testingClassifier} onClick={onTestClassifier}>
              {testingClassifier ? "Testing…" : "Test connection"}
            </Button>
          )}
        </div>

        <SystemCacheTestBadge result={classifierProbe} />

        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <Field id="cache-classifier-backend" label="Classifier engine">
            <Select
              id="cache-classifier-backend"
              value={config.classifierBackend}
              options={CLASSIFIER_BACKEND_OPTIONS}
              disabled={!editable}
              onValueChange={(value) => onPatch({ classifierBackend: value as ClassifierBackendKind })}
            />
          </Field>
          {showHttp && (
            <TextField
              id="cache-classifier-model"
              label="SystemOne model ID"
              type="text"
              mono
              disabled={!editable}
              placeholder="systemone-volatility-v1"
              value={config.classifierModel ?? ""}
              onChange={(value) => onPatch({ classifierModel: value || null })}
            />
          )}
        </div>

        {showHttp && (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <TextField
              id="cache-classifier-url"
              label="SystemOne HTTP endpoint"
              type="url"
              mono
              disabled={!editable}
              placeholder="http://systemone:8090/classify"
              value={config.classifierBaseUrl ?? ""}
              onChange={(value) => onPatch({ classifierBaseUrl: value || null })}
            />
            <SystemCacheSecretSlot
              id="cache-classifier-key"
              label="SystemOne API key"
              configured={classifierConfigured}
              value={secrets.classifier}
              clear={secrets.clearClassifier}
              disabled={!editable}
              onChange={(value) => onSecretPatch({ classifier: value })}
              onClearChange={(clearClassifier) => onSecretPatch({ clearClassifier })}
            />
          </div>
        )}

        <SystemOneTester backend={config.classifierBackend} />
      </div>

      {capacityBudgetsCard(props)}
    </div>
  )
}
