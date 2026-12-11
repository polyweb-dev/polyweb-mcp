import { AlertTriangle } from "lucide-react"
import type {
  CacheBackendKind,
  CacheConnectionTestResult,
  CacheRetrievalMode,
  EmbeddingBackendKind,
  RerankBackendKind,
  SystemCacheConfig,
} from "@/domains/cache"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { Select } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"
import {
  BACKEND_OPTIONS,
  EMBEDDING_BACKEND_OPTIONS,
  INFRA_BOUNDS,
  RERANK_BACKEND_OPTIONS,
  RETRIEVAL_MODE_OPTIONS,
} from "../../model/systemCacheForm"
import type { SecretDrafts } from "../../model/systemCacheForm"
import { NumberSettingControl } from "../NumberSettingControl"
import { SystemCacheSecretSlot } from "./SystemCacheSecretSlot"
import { SystemCacheTestBadge } from "./SystemCacheTestBadge"

export interface SystemCacheEndpointsCardProps {
  config: SystemCacheConfig
  secrets: SecretDrafts
  formKey: string
  qdrantConfigured: boolean
  embeddingConfigured: boolean
  rerankConfigured: boolean
  qdrantCollectionInvalid: boolean
  embeddingDimensionsInvalid: boolean
  namespaceResetWarning: boolean
  editable: boolean
  testingVectorStore: boolean
  testingEmbedding: boolean
  testingRerank: boolean
  vectorStoreProbe?: CacheConnectionTestResult
  embeddingProbe?: CacheConnectionTestResult
  rerankProbe?: CacheConnectionTestResult
  onPatch: (patch: Partial<SystemCacheConfig>) => void
  onSecretPatch: (patch: Partial<SecretDrafts>) => void
  onFieldValidity: (fieldId: string, valid: boolean) => void
  onTestVectorStore: () => void
  onTestEmbedding: () => void
  onTestRerank: () => void
}

function qdrantFields(props: SystemCacheEndpointsCardProps) {
  const { config, secrets, qdrantConfigured, qdrantCollectionInvalid, editable, onPatch, onSecretPatch } = props
  const collectionError = qdrantCollectionInvalid
    ? "Use 1–128 letters, digits, dots, hyphens, or underscores starting with a letter or digit."
    : undefined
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
        label="Collection name"
        type="text"
        mono
        disabled={!editable}
        placeholder="polyweb_semantic_cache"
        value={config.qdrantCollection}
        {...(collectionError !== undefined ? { error: collectionError } : {})}
        onChange={(value) => onPatch({ qdrantCollection: value })}
      />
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

function embeddingFields(props: SystemCacheEndpointsCardProps) {
  const { config, secrets, formKey, embeddingConfigured, editable, onPatch, onSecretPatch, onFieldValidity } = props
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
        <Field id="cache-embedding-dims" label="Dimensions">
          <NumberSettingControl
            key={`dims:${formKey}`}
            id="cache-embedding-dims"
            label="Dimensions"
            value={config.embeddingDimensions}
            bounds={INFRA_BOUNDS.embeddingDimensions}
            disabled={!editable}
            onChange={(embeddingDimensions) => onPatch({ embeddingDimensions })}
            onValidity={(valid) => onFieldValidity("embeddingDimensions", valid)}
          />
        </Field>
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

function rerankerFields(props: SystemCacheEndpointsCardProps) {
  const { config, secrets, rerankConfigured, editable, onPatch, onSecretPatch } = props
  if (config.rerankBackend === "none") return null
  return (
    <div className="space-y-3">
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
    </div>
  )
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

function vectorStorePanel(props: SystemCacheEndpointsCardProps) {
  const { config, qdrantCollectionInvalid, editable, testingVectorStore, vectorStoreProbe, onPatch, onTestVectorStore } = props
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
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={testingVectorStore || qdrantCollectionInvalid}
            onClick={onTestVectorStore}
          >
            {testingVectorStore ? "Testing…" : "Test connection"}
          </Button>
        )}
      </div>
      <SystemCacheTestBadge result={vectorStoreProbe} />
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

function embeddingPanel(props: SystemCacheEndpointsCardProps) {
  const {
    config,
    embeddingDimensionsInvalid,
    namespaceResetWarning,
    editable,
    testingEmbedding,
    embeddingProbe,
    onPatch,
    onTestEmbedding,
  } = props
  return (
    <div className="fs-panel flex h-full flex-col gap-4 p-4">
      <div className="flex items-start justify-between gap-3 border-b border-[var(--hairline)] pb-3">
        <div>
          <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Embedding model</h4>
          <p className="text-[12px] text-[var(--muted)]">
            Dense query encoder for semantic and hybrid cache recall
          </p>
        </div>
        {editable && config.embeddingBackend !== "none" && (
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={testingEmbedding || embeddingDimensionsInvalid}
            onClick={onTestEmbedding}
          >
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
  )
}

function rerankerPanel(props: SystemCacheEndpointsCardProps) {
  const { config, editable, testingRerank, rerankProbe, onPatch, onTestRerank } = props
  return (
    <div className="fs-panel flex h-full flex-col gap-4 p-4">
      <div className="flex items-start justify-between gap-3 border-b border-[var(--hairline)] pb-3">
        <div>
          <h4 className="text-[13px] font-medium text-[var(--text-strong)]">Reranker model</h4>
          <p className="text-[12px] text-[var(--muted)]">
            Cross-encoder verifying gray-zone semantic cache matches symmetrically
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
  )
}

/**
 * Vector storage backend, retrieval strategy, embedding model, and reranker
 * model configuration cards with validated inputs and target-scoped probes.
 */
export function SystemCacheEndpointsCard(props: SystemCacheEndpointsCardProps) {
  return (
    <div className="space-y-4">
      {vectorStorePanel(props)}
      <div className="grid grid-cols-1 items-stretch gap-4 lg:grid-cols-2">
        {embeddingPanel(props)}
        {rerankerPanel(props)}
      </div>
    </div>
  )
}
