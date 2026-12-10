import type {
  CacheConnectionTestResult,
  ClassifierBackendKind,
  SystemCacheConfig,
} from "@/domains/cache"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { NumericField } from "@/shared/ui/NumericField"
import { Select } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"
import { CLASSIFIER_BACKEND_OPTIONS } from "../../model/systemCacheForm"
import type { SecretDrafts } from "../../model/systemCacheForm"
import { SystemCacheSecretSlot } from "./SystemCacheSecretSlot"
import { SystemCacheTestBadge } from "./SystemCacheTestBadge"
import { SystemOneTester } from "./SystemOneTester"

const BYTES_PER_MIB = 1024 * 1024

export interface SystemClassifierCardProps {
  config: SystemCacheConfig
  secrets: SecretDrafts
  classifierConfigured: boolean
  editable: boolean
  testingClassifier: boolean
  classifierProbe?: CacheConnectionTestResult
  onPatch: (patch: Partial<SystemCacheConfig>) => void
  onSecretPatch: (patch: Partial<SecretDrafts>) => void
  onTestClassifier: () => void
}

function positiveIntPatch(
  raw: string,
  apply: (value: number) => void
) {
  const n = Number.parseInt(raw, 10)
  if (Number.isFinite(n) && n > 0) apply(n)
}

function capacityBudgetsCard(
  config: SystemCacheConfig,
  editable: boolean,
  onPatch: (patch: Partial<SystemCacheConfig>) => void
) {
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
        <NumericField
          id="cache-max-mb"
          label="Max cache size (MB)"
          min={16}
          step={16}
          disabled={!editable}
          value={String(maxCacheMb)}
          onChange={(v) => positiveIntPatch(v, (mb) => onPatch({ maxCacheBytes: mb * BYTES_PER_MIB }))}
        />
        <NumericField
          id="cache-max-entries"
          label="Max cached entries"
          min={100}
          step={1000}
          disabled={!editable}
          value={String(config.maxEntries)}
          onChange={(v) => positiveIntPatch(v, (maxEntries) => onPatch({ maxEntries }))}
        />
        <NumericField
          id="cache-lookup-timeout"
          label="Lookup timeout (ms)"
          min={25}
          step={25}
          disabled={!editable}
          value={String(config.lookupTimeoutMs)}
          onChange={(v) => positiveIntPatch(v, (lookupTimeoutMs) => onPatch({ lookupTimeoutMs }))}
        />
        <NumericField
          id="cache-cleanup-interval"
          label="Cleanup interval (sec)"
          min={30}
          step={30}
          disabled={!editable}
          value={String(config.cleanupIntervalSeconds)}
          onChange={(v) =>
            positiveIntPatch(v, (cleanupIntervalSeconds) => onPatch({ cleanupIntervalSeconds }))
          }
        />
      </div>
    </div>
  )
}

/**
 * Volatility classifier (SystemOne mock / HTTP endpoint / heuristic) + capacity
 * and latency budget controls.
 */
export function SystemClassifierCard({
  config,
  secrets,
  classifierConfigured,
  editable,
  testingClassifier,
  classifierProbe,
  onPatch,
  onSecretPatch,
  onTestClassifier,
}: SystemClassifierCardProps) {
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

      {capacityBudgetsCard(config, editable, onPatch)}
    </div>
  )
}
