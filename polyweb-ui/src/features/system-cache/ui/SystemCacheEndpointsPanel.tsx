import { AlertTriangle } from "lucide-react"
import {
  CACHE_BACKENDS, CACHE_RETRIEVAL_MODES, CLASSIFIER_BACKENDS, EMBEDDING_BACKENDS, RERANK_BACKENDS,
  type CacheTestTarget, type CacheVaultSlot, type EmbeddingBackendKind, type RerankBackendKind, type SystemCacheConfig,
} from "@/domains/cache"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { NumericField } from "@/shared/ui/NumericField"
import { Select, type SelectOption } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"
import {
  BACKEND_OPTIONS, EMBEDDING_BACKEND_OPTIONS, EMBEDDING_PRESETS, NUMERIC_SPECS, RERANK_BACKEND_OPTIONS, RERANK_PRESETS, RETRIEVAL_MODE_OPTIONS,
  CLASSIFIER_PRESETS, classifierOptions, matchClassifierPreset, matchEmbeddingPreset, matchRerankPreset, pickEnum, type CachePreset, type InfraErrorField,
} from "../model/systemCacheForm"
import type { SystemCacheController } from "../model/useSystemCacheController"
import { CachePresetSelect } from "./CachePresetSelect"
import { SystemCacheSecretSlot } from "./SystemCacheSecretSlot"
import { SystemCacheTestBadge } from "./SystemCacheTestBadge"

type EnumKey = "backend" | "retrieval_mode" | "embedding_backend" | "rerank_backend" | "classifier_backend"
type NullableStrKey = "qdrant_url" | "embedding_base_url" | "embedding_model" | "rerank_base_url" | "rerank_model" | "classifier_base_url" | "classifier_model"

function renderHeader(title: string, description: string) {
  return <div className="border-b border-[var(--hairline)] pb-3"><h3 className="fs-section-title">{title}</h3><p className="mt-0.5 text-[12px] text-[var(--muted)]">{description}</p></div>
}
function renderEnumSelect<K extends EnumKey>(ctrl: SystemCacheController, opts: { id: string; label: string; field: K; allowed: readonly SystemCacheConfig[K][]; items: SelectOption[] }) {
  return (
    <Field id={opts.id} label={opts.label}>
      <Select
        id={opts.id} ariaLabel={opts.label} align="end" value={ctrl.current?.[opts.field] ?? ""} options={opts.items} disabled={ctrl.busy}
        renderValue={(selected) => <span className="truncate">{opts.items.find((o) => o.value === selected)?.label ?? selected}</span>}
        onValueChange={(next) => { const picked = pickEnum(opts.allowed, next); if (picked) ctrl.patchConfig({ [opts.field]: picked }) }}
      />
    </Field>
  )
}
function renderMono(ctrl: SystemCacheController, opts: { id: string; label: string; field: NullableStrKey; placeholder: string; type?: "url" | "text"; errorField?: InfraErrorField }) {
  return (
    <TextField
      id={opts.id} label={opts.label} type={opts.type ?? "text"} mono disabled={ctrl.busy} placeholder={opts.placeholder}
      value={ctrl.current?.[opts.field] ?? ""} error={opts.errorField ? (ctrl.fieldErrors[opts.errorField] ?? null) : null}
      onChange={(v) => ctrl.patchConfig({ [opts.field]: v || null })}
    />
  )
}
const KEYLESS = "Leave empty for a self-hosted endpoint without auth"
const SLOT_HINTS: Partial<Record<CacheVaultSlot, string>> = {
  embedding: `Required for OpenRouter and OpenAI. ${KEYLESS}`, rerank: `Required for OpenRouter and Cohere. ${KEYLESS}`, classifier: `Required for OpenRouter. ${KEYLESS}`,
}
// [endpoint URL, model ID] placeholders per provider.
const EMBED_HINTS: Record<EmbeddingBackendKind, readonly [string, string]> = {
  none: ["", ""], tei: ["http://tei-embedder:8080", "jinaai/jina-embeddings-v2-small-en"], openai_compat: ["https://openrouter.ai/api/v1", "baai/bge-m3"], fastembed: ["", "BAAI/bge-small-en-v1.5"],
}
const RERANK_HINTS: Record<RerankBackendKind, readonly [string, string]> = {
  none: ["", ""], tei: ["http://tei-reranker:8081", "BAAI/bge-reranker-v2-m3"], openai_compat: ["https://openrouter.ai/api/v1", "mongodb/rerank-3-lite"], cohere_v2: ["https://api.cohere.com", "rerank-v3.5"],
}
function renderPreset<T extends Partial<SystemCacheConfig>>(ctrl: SystemCacheController, opts: { id: string; presets: readonly CachePreset<T>[]; active: string | null; off: boolean; fills: string }) {
  return (
    <CachePresetSelect
      id={opts.id} label="Preset" presets={opts.presets} activePresetId={opts.active} disabled={ctrl.busy} emptyLabel={opts.off ? "Choose a preset" : undefined}
      hint={`Optional. Fills the ${opts.fills}; any edit switches to Custom`} onApply={(preset) => ctrl.patchConfig(preset.patch)}
    />
  )
}
function renderSlot(ctrl: SystemCacheController, slot: CacheVaultSlot, id: string, label: string) {
  if (!ctrl.loaded) return null
  return <SystemCacheSecretSlot id={id} label={label} configured={ctrl.loaded.secrets[`${slot}_configured`]} hint={SLOT_HINTS[slot]} value={ctrl.secrets.values[slot]} clear={ctrl.secrets.clear[slot]} disabled={ctrl.busy} onChange={(value) => ctrl.updateSecret(slot, { value })} onClearChange={(clear) => ctrl.updateSecret(slot, { clear })} />
}
function renderProbeFooter(ctrl: SystemCacheController, target: CacheTestTarget, pushBottom = false) {
  const state = ctrl.probes[target], testing = state?.status === "testing"
  return (
    <div className={`${pushBottom ? "mt-auto " : ""}flex min-w-0 flex-wrap items-center gap-3 border-t border-[var(--hairline)] pt-3`}>
      <Button type="button" size="form" variant="outline" disabled={ctrl.busy || testing} aria-busy={testing || undefined} onClick={() => ctrl.testConnection(target)}>Test connection</Button>
      <SystemCacheTestBadge state={state} />
    </div>
  )
}

const COLLECTION_ID = "cache-qdrant-collection"
/** The fingerprint-scoped collection in use, shown only while the draft still names the saved base collection. */
function collectionHint(ctrl: SystemCacheController, draftName: string) {
  const active = ctrl.loaded?.effective_qdrant_collection
  if (!active || draftName.trim() !== ctrl.loaded?.config.qdrant_collection.trim()) return "Suffixed automatically with the active embedding fingerprint"
  return <>Active collection: <span className="font-mono break-all text-[var(--text)]">{active}</span></>
}
function renderCollectionField(ctrl: SystemCacheController, current: SystemCacheConfig) {
  const error = ctrl.fieldErrors.qdrant_collection ?? null
  return (
    <Field id={COLLECTION_ID} label="Collection name" error={error} hint={collectionHint(ctrl, current.qdrant_collection)}>
      <input
        id={COLLECTION_ID} type="text" disabled={ctrl.busy} placeholder="polyweb_semantic_cache" value={current.qdrant_collection}
        aria-describedby={error ? `${COLLECTION_ID}-error` : `${COLLECTION_ID}-hint`} aria-invalid={error ? true : undefined}
        onChange={(event) => ctrl.patchConfig({ qdrant_collection: event.target.value })} className="fs-input font-mono text-[12px]"
      />
    </Field>
  )
}

function renderVectorPanel(ctrl: SystemCacheController) {
  const { current } = ctrl
  if (!current) return null
  return (
    <section aria-label="Vector storage" className="fs-panel space-y-4 p-5">
      {renderHeader("Vector storage and retrieval", "Embedded SQLite locally or external Qdrant over HTTP")}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        {renderEnumSelect(ctrl, { id: "cache-backend", label: "Vector store", field: "backend", allowed: CACHE_BACKENDS, items: BACKEND_OPTIONS })}
        {renderEnumSelect(ctrl, { id: "cache-retrieval-mode", label: "Retrieval strategy", field: "retrieval_mode", allowed: CACHE_RETRIEVAL_MODES, items: RETRIEVAL_MODE_OPTIONS })}
      </div>
      {current.backend === "qdrant" && (
        <div className="grid grid-cols-1 gap-4 border-t border-[var(--hairline)] pt-4 xl:grid-cols-2">
          {renderMono(ctrl, { id: "cache-qdrant-url", label: "Qdrant URL", field: "qdrant_url", type: "url", placeholder: "http://qdrant:6333", errorField: "qdrant_url" })}
          {renderCollectionField(ctrl, current)}
          <div className="xl:col-span-2">{renderSlot(ctrl, "qdrant", "cache-qdrant-key", "Qdrant API key")}</div>
        </div>
      )}
      {current.backend === "qdrant" && renderProbeFooter(ctrl, "vector_store")}
    </section>
  )
}

function renderEmbeddingPanel(ctrl: SystemCacheController) {
  const { current } = ctrl
  if (!current) return null
  const backend = current.embedding_backend, showHttp = backend === "tei" || backend === "openai_compat"
  const [urlHint, modelHint] = EMBED_HINTS[backend]
  return (
    <section aria-label="Embedding model" className="fs-panel flex h-full flex-col gap-4 p-5">
      {renderHeader("Embedding model", "Dense query encoder for semantic and hybrid recall")}
      {ctrl.namespaceWarn && (
        <div role="status" className="flex items-start gap-2 rounded-md border border-[color-mix(in_srgb,var(--status-warning)_40%,transparent)] bg-[var(--surface)] px-3 py-2 text-[12px] text-[var(--status-warning)]">
          <AlertTriangle className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
          <span>Changing the embedding provider, model, or dimensions isolates a fresh vector namespace</span>
        </div>
      )}
      {renderEnumSelect(ctrl, { id: "cache-embedding-backend", label: "Embedding provider", field: "embedding_backend", allowed: EMBEDDING_BACKENDS, items: EMBEDDING_BACKEND_OPTIONS })}
      {renderPreset(ctrl, { id: "cache-embedding-preset", presets: EMBEDDING_PRESETS, active: ctrl.fieldErrors.embedding_dimensions ? null : matchEmbeddingPreset(current), off: backend === "none", fills: "provider, endpoint, model, and dimensions" })}
      {backend !== "none" && (
        <div className="space-y-4 border-t border-[var(--hairline)] pt-4">
          {showHttp && renderMono(ctrl, { id: "cache-embedding-url", label: "Endpoint URL", field: "embedding_base_url", type: "url", placeholder: urlHint, errorField: "embedding_base_url" })}
          <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            {renderMono(ctrl, { id: "cache-embedding-model", label: "Model ID", field: "embedding_model", placeholder: modelHint })}
            <NumericField id={NUMERIC_SPECS.embedding_dimensions.id} label="Dimensions" min={NUMERIC_SPECS.embedding_dimensions.min} step={1} value={ctrl.numericTexts.embedding_dimensions} disabled={ctrl.busy} error={ctrl.fieldErrors.embedding_dimensions} onChange={(text) => ctrl.setNumericText("embedding_dimensions", text)} />
          </div>
          {showHttp && renderSlot(ctrl, "embedding", "cache-embedding-key", "Embedding API key")}
        </div>
      )}
      {backend !== "none" && renderProbeFooter(ctrl, "embedding", true)}
    </section>
  )
}

function renderRerankerPanel(ctrl: SystemCacheController) {
  const { current } = ctrl
  if (!current) return null
  const backend = current.rerank_backend, [urlHint, modelHint] = RERANK_HINTS[backend]
  return (
    <section aria-label="Reranker model" className="fs-panel flex h-full flex-col gap-4 p-5">
      {renderHeader("Reranker model", "Cross-encoder verifying gray-zone semantic cache matches")}
      {renderEnumSelect(ctrl, { id: "cache-rerank-backend", label: "Reranker provider", field: "rerank_backend", allowed: RERANK_BACKENDS, items: RERANK_BACKEND_OPTIONS })}
      {renderPreset(ctrl, { id: "cache-rerank-preset", presets: RERANK_PRESETS, active: matchRerankPreset(current), off: backend === "none", fills: "provider, endpoint, and model" })}
      {backend !== "none" && (
        <div className="space-y-4 border-t border-[var(--hairline)] pt-4">
          {renderMono(ctrl, { id: "cache-rerank-url", label: "Endpoint URL", field: "rerank_base_url", type: "url", placeholder: urlHint, errorField: "rerank_base_url" })}
          {renderMono(ctrl, { id: "cache-rerank-model", label: "Model ID", field: "rerank_model", placeholder: modelHint })}
          {renderSlot(ctrl, "rerank", "cache-rerank-key", "Reranker API key")}
        </div>
      )}
      {backend !== "none" && renderProbeFooter(ctrl, "rerank", true)}
    </section>
  )
}

function renderClassifierPanel(ctrl: SystemCacheController) {
  if (!ctrl.current) return null
  const showHttp = ctrl.current.classifier_backend === "systemone_http"
  return (
    <section aria-label="Volatility classifier" className="fs-panel space-y-4 p-5">
      {renderHeader("Query volatility classifier", "Assigns evergreen, semi-static, dynamic, or real-time lifetimes")}
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        {renderEnumSelect(ctrl, { id: "cache-classifier-backend", label: "Classifier engine", field: "classifier_backend", allowed: CLASSIFIER_BACKENDS, items: classifierOptions(ctrl.current.classifier_backend) })}
        {showHttp && (
          <CachePresetSelect
            id="cache-classifier-preset" label="Preset" presets={CLASSIFIER_PRESETS} activePresetId={matchClassifierPreset(ctrl.current)} disabled={ctrl.busy}
            hint="Optional. Fills the endpoint and model; any edit switches to Custom" onApply={(preset) => ctrl.patchConfig(preset.patch)}
          />
        )}
      </div>
      {showHttp && (
        <div className="grid grid-cols-1 gap-4 border-t border-[var(--hairline)] pt-4 xl:grid-cols-2">
          {renderMono(ctrl, { id: "cache-classifier-url", label: "Endpoint URL", field: "classifier_base_url", type: "url", placeholder: "https://openrouter.ai", errorField: "classifier_base_url" })}
          {renderMono(ctrl, { id: "cache-classifier-model", label: "Model ID", field: "classifier_model", placeholder: "typesafe/jev-1.14" })}
          {renderSlot(ctrl, "classifier", "cache-classifier-key", "Classifier API key")}
        </div>
      )}
      {renderProbeFooter(ctrl, "classifier")}
    </section>
  )
}

/** Core system cache infrastructure panels: storage, embedding, reranker, and classifier. */
export function SystemCacheEndpointsPanel({ ctrl }: { ctrl: SystemCacheController }) {
  return (
    <div className="space-y-6">
      {renderVectorPanel(ctrl)}
      <div className="grid grid-cols-1 items-stretch gap-6 xl:grid-cols-2">{renderEmbeddingPanel(ctrl)}{renderRerankerPanel(ctrl)}</div>
      {renderClassifierPanel(ctrl)}
    </div>
  )
}
