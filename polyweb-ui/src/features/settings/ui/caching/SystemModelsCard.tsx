import { AlertTriangle } from "lucide-react"
import type {
  CacheConnectionTestResult,
  EmbeddingBackendKind,
  RerankBackendKind,
  RerankProtocolKind,
  SystemCacheConfig,
} from "@/domains/cache"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { NumericField } from "@/shared/ui/NumericField"
import { Select } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"
import {
  EMBEDDING_BACKEND_OPTIONS,
  RERANK_BACKEND_OPTIONS,
  RERANK_PROTOCOL_OPTIONS,
} from "../../model/systemCacheForm"
import type { SecretDrafts } from "../../model/systemCacheForm"
import { SystemCacheSecretSlot } from "./SystemCacheSecretSlot"
import { SystemCacheTestBadge } from "./SystemCacheTestBadge"

export interface SystemModelsCardProps {
  config: SystemCacheConfig
  secrets: SecretDrafts
  embeddingConfigured: boolean
  rerankConfigured: boolean
  namespaceResetWarning: boolean
  editable: boolean
  testingEmbedding: boolean
  testingRerank: boolean
  embeddingProbe?: CacheConnectionTestResult
  rerankProbe?: CacheConnectionTestResult
  onPatch: (patch: Partial<SystemCacheConfig>) => void
  onSecretPatch: (patch: Partial<SecretDrafts>) => void
  onTestEmbedding: () => void
  onTestRerank: () => void
}

function namespaceBanner(show: boolean) {
  if (!show) return null
  return (
    <div
      role="status"
      className="flex items-start gap-2 rounded border border-[color-mix(in_srgb,var(--status-warning)_45%,transparent)] bg-[color-mix(in_srgb,var(--status-warning)_10%,transparent)] px-3 py-2 text-[12px] text-[var(--status-warning)]"
    >
      <AlertTriangle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
      <span>
        Changing the embedding provider, model, or dimensions isolates a fresh vector namespace so incompatible vectors are never mixed.
      </span>
    </div>
  )
}

function embeddingFields(props: SystemModelsCardProps) {
  const { config, secrets, embeddingConfigured, editable, onPatch, onSecretPatch } = props
  if (config.embeddingBackend === "none") return null
  const showHttp = config.embeddingBackend === "tei" || config.embeddingBackend === "openai_compat"
  return (
    <div className="space-y-3">
      {showHttp && (
        <TextField
          id="cache-embedding-url"
          label="Endpoint base URL"
          type="url"
          mono
          disabled={!editable}
          placeholder="http://tei-embedder:8080"
          value={config.embeddingBaseUrl ?? ""}
          onChange={(value) => onPatch({ embeddingBaseUrl: value || null })}
        />
      )}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
        <div className="sm:col-span-2">
          <TextField
            id="cache-embedding-model"
            label="Model ID"
            type="text"
            mono
            disabled={!editable}
            placeholder="jinaai/jina-embeddings-v2-small-en"
            value={config.embeddingModel ?? ""}
            onChange={(value) => onPatch({ embeddingModel: value || null })}
          />
        </div>
        <NumericField
          id="cache-embedding-dims"
          label="Dimensions"
          min={32}
          step={1}
          disabled={!editable}
          value={String(config.embeddingDimensions)}
          onChange={(value) => {
            const n = Number.parseInt(value, 10)
            if (Number.isFinite(n)) onPatch({ embeddingDimensions: n })
          }}
        />
      </div>
      {showHttp && (
        <SystemCacheSecretSlot
          id="cache-embedding-key"
          label="Embedding API key"
          configured={embeddingConfigured}
          value={secrets.embedding}
          clear={secrets.clearEmbedding}
          disabled={!editable}
          onChange={(value) => onSecretPatch({ embedding: value })}
          onClearChange={(clearEmbedding) => onSecretPatch({ clearEmbedding })}
        />
      )}
    </div>
  )
}

function rerankerFields(props: SystemModelsCardProps) {
  const { config, secrets, rerankConfigured, editable, onPatch, onSecretPatch } = props
  if (config.rerankBackend === "none") return null
  const showHttp = config.rerankBackend === "http"
  return (
    <div className="space-y-3">
      {showHttp && (
        <>
          <Field id="cache-rerank-protocol" label="Endpoint protocol">
            <Select
              id="cache-rerank-protocol"
              value={config.rerankProtocol}
              options={RERANK_PROTOCOL_OPTIONS}
              disabled={!editable}
              onValueChange={(value) => onPatch({ rerankProtocol: value as RerankProtocolKind })}
            />
          </Field>
          <TextField
            id="cache-rerank-url"
            label="Endpoint base URL"
            type="url"
            mono
            disabled={!editable}
            placeholder="http://tei-reranker:8080"
            value={config.rerankBaseUrl ?? ""}
            onChange={(value) => onPatch({ rerankBaseUrl: value || null })}
          />
        </>
      )}
      <TextField
        id="cache-rerank-model"
        label="Model ID"
        type="text"
        mono
        disabled={!editable}
        placeholder="cross-encoder/ms-marco-MiniLM-L6-v2"
        value={config.rerankModel ?? ""}
        onChange={(value) => onPatch({ rerankModel: value || null })}
      />
      {showHttp && (
        <SystemCacheSecretSlot
          id="cache-rerank-key"
          label="Reranker API key"
          configured={rerankConfigured}
          value={secrets.rerank}
          clear={secrets.clearRerank}
          disabled={!editable}
          onChange={(value) => onSecretPatch({ rerank: value })}
          onClearChange={(clearRerank) => onSecretPatch({ clearRerank })}
        />
      )}
    </div>
  )
}

/**
 * Embedding and reranker model/provider configuration cards with encrypted vault
 * key slots, live dimension-aware connection tests, and namespace-reset warning.
 */
export function SystemModelsCard(props: SystemModelsCardProps) {
  const {
    config,
    namespaceResetWarning,
    editable,
    testingEmbedding,
    testingRerank,
    embeddingProbe,
    rerankProbe,
    onPatch,
    onTestEmbedding,
    onTestRerank,
  } = props

  return (
    <div className="grid grid-cols-1 items-stretch gap-4 lg:grid-cols-2">
      <div className="fs-panel flex h-full flex-col gap-4 p-4">
        <div className="flex items-start justify-between gap-3 border-b border-[var(--hairline)] pb-3">
          <div>
            <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Embedding model</h4>
            <p className="text-[12px] text-[var(--muted)]">
              Dense query encoder for semantic and hybrid cache recall
            </p>
          </div>
          {editable && config.embeddingBackend !== "none" && (
            <Button type="button" size="sm" variant="outline" disabled={testingEmbedding} onClick={onTestEmbedding}>
              {testingEmbedding ? "Testing…" : "Test connection"}
            </Button>
          )}
        </div>
        {namespaceBanner(namespaceResetWarning)}
        <SystemCacheTestBadge result={embeddingProbe} />
        <Field id="cache-embedding-backend" label="Embedding provider">
          <Select
            id="cache-embedding-backend"
            value={config.embeddingBackend}
            options={EMBEDDING_BACKEND_OPTIONS}
            disabled={!editable}
            onValueChange={(value) => onPatch({ embeddingBackend: value as EmbeddingBackendKind })}
          />
        </Field>
        {embeddingFields(props)}
      </div>

      <div className="fs-panel flex h-full flex-col gap-4 p-4">
        <div className="flex items-start justify-between gap-3 border-b border-[var(--hairline)] pb-3">
          <div>
            <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Reranker model</h4>
            <p className="text-[12px] text-[var(--muted)]">
              Verifies gray-zone semantic matches and optionally reranks fan-out snippets
            </p>
          </div>
          {editable && config.rerankBackend !== "none" && (
            <Button type="button" size="sm" variant="outline" disabled={testingRerank} onClick={onTestRerank}>
              {testingRerank ? "Testing…" : "Test connection"}
            </Button>
          )}
        </div>
        <SystemCacheTestBadge result={rerankProbe} />
        <Field id="cache-rerank-backend" label="Reranker backend">
          <Select
            id="cache-rerank-backend"
            value={config.rerankBackend}
            options={RERANK_BACKEND_OPTIONS}
            disabled={!editable}
            onValueChange={(value) => onPatch({ rerankBackend: value as RerankBackendKind })}
          />
        </Field>
        {rerankerFields(props)}
      </div>
    </div>
  )
}
