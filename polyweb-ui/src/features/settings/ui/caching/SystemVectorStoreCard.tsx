import type {
  CacheBackendKind,
  CacheConnectionTestResult,
  CacheRetrievalMode,
  SystemCacheConfig,
} from "@/domains/cache"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { NumericField } from "@/shared/ui/NumericField"
import { Select } from "@/shared/ui/select"
import { Switch } from "@/shared/ui/Switch"
import { TextField } from "@/shared/ui/TextField"
import { BACKEND_OPTIONS, RETRIEVAL_MODE_OPTIONS } from "../../model/systemCacheForm"
import type { SecretDrafts } from "../../model/systemCacheForm"
import { SystemCacheSecretSlot } from "./SystemCacheSecretSlot"
import { SystemCacheTestBadge } from "./SystemCacheTestBadge"

export interface SystemVectorStoreCardProps {
  config: SystemCacheConfig
  secrets: SecretDrafts
  qdrantConfigured: boolean
  editable: boolean
  testing: boolean
  probeResult?: CacheConnectionTestResult
  onPatch: (patch: Partial<SystemCacheConfig>) => void
  onSecretPatch: (patch: Partial<SecretDrafts>) => void
  onTest: () => void
}

function qdrantFields(props: SystemVectorStoreCardProps) {
  const { config, secrets, qdrantConfigured, editable, onPatch, onSecretPatch } = props
  return (
    <div className="grid grid-cols-1 gap-4 border-t border-[var(--hairline)] pt-4 md:grid-cols-2">
      <TextField
        id="cache-qdrant-url"
        label="Qdrant HTTP URL"
        type="url"
        mono
        disabled={!editable}
        placeholder="http://qdrant:6333"
        value={config.qdrantUrl ?? ""}
        onChange={(value) => onPatch({ qdrantUrl: value || null })}
      />
      <TextField
        id="cache-qdrant-collection"
        label="Collection prefix"
        type="text"
        mono
        disabled={!editable}
        placeholder="polyweb_semantic_cache"
        value={config.qdrantCollection}
        onChange={(value) => onPatch({ qdrantCollection: value })}
      />
      <NumericField
        id="cache-qdrant-grpc-port"
        label="Qdrant gRPC port"
        min={1}
        step={1}
        disabled={!editable}
        value={String(config.qdrantGrpcPort)}
        onChange={(value) => {
          const n = Number.parseInt(value, 10)
          if (Number.isFinite(n)) onPatch({ qdrantGrpcPort: n })
        }}
      />
      <div className="flex items-end pb-1">
        <Switch
          checked={config.qdrantPreferGrpc}
          disabled={!editable}
          label="Prefer gRPC transport"
          description="Falls back to HTTP REST automatically when gRPC is unavailable"
          onChange={(checked) => onPatch({ qdrantPreferGrpc: checked })}
        />
      </div>
      <div className="md:col-span-2">
        <SystemCacheSecretSlot
          id="cache-qdrant-key"
          label="Qdrant API key"
          configured={qdrantConfigured}
          value={secrets.qdrant}
          clear={secrets.clearQdrant}
          disabled={!editable}
          onChange={(value) => onSecretPatch({ qdrant: value })}
          onClearChange={(clearQdrant) => onSecretPatch({ clearQdrant })}
        />
      </div>
    </div>
  )
}

/**
 * Vector database storage & retrieval strategy card. Supports zero-dependency
 * embedded SQLite or an external Qdrant cluster swappable for enterprise deployments.
 */
export function SystemVectorStoreCard(props: SystemVectorStoreCardProps) {
  const { config, editable, testing, probeResult, onPatch, onTest } = props

  return (
    <div className="fs-panel space-y-4 p-4">
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--hairline)] pb-3">
        <div>
          <h4 className="text-[13px] font-medium text-[var(--text-strong)]">
            Vector storage and retrieval strategy
          </h4>
          <p className="text-[12px] text-[var(--muted)]">
            Decoupled vector backend — use embedded SQLite locally or Qdrant via Docker / enterprise vector clusters.
          </p>
        </div>
        {editable && (
          <Button type="button" size="sm" variant="outline" disabled={testing} onClick={onTest}>
            {testing ? "Testing…" : "Test connection"}
          </Button>
        )}
      </div>

      <SystemCacheTestBadge result={probeResult} />

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <Field id="cache-backend" label="Vector database backend">
          <Select
            id="cache-backend"
            value={config.backend}
            options={BACKEND_OPTIONS}
            disabled={!editable}
            onValueChange={(value) => onPatch({ backend: value as CacheBackendKind })}
          />
        </Field>
        <Field id="cache-retrieval-mode" label="Retrieval strategy">
          <Select
            id="cache-retrieval-mode"
            value={config.retrievalMode}
            options={RETRIEVAL_MODE_OPTIONS}
            disabled={!editable}
            onValueChange={(value) => onPatch({ retrievalMode: value as CacheRetrievalMode })}
          />
        </Field>
      </div>

      {config.backend === "qdrant" && qdrantFields(props)}
    </div>
  )
}
