import {
  CLASSIFIER_PRESETS, CachePresetSelect, CacheTestBadge, RERANK_PRESETS, matchClassifierPreset, matchRerankPreset,
  type ProjectCacheModelOverrides, type ProjectCacheModelSlot, type ProjectCacheModelsResponse,
} from "@/domains/cache"
import { Button } from "@/shared/ui/button"
import { Field } from "@/shared/ui/Field"
import { SecretSlot } from "@/shared/ui/SecretSlot"
import { Select, type SelectOption } from "@/shared/ui/select"
import { Tag } from "@/shared/ui/Tag"
import { TextField } from "@/shared/ui/TextField"
import {
  INHERIT, classifierProviderOptions, pickClassifierBackend, pickRerankBackend, rerankProviderOptions, systemDefaultSummary, usesEndpoint,
} from "../model/projectCacheModelsForm"
import type { ProjectCacheModelsController } from "../model/useProjectCacheModelsController"

const KEYLESS = "Leave empty for a self-hosted endpoint without auth"
const LOCKED_KEY_NOTE = "Changing this key needs permission to manage private credentials"

interface SlotCopy {
  title: string; description: string; providerLabel: string; keyLabel: string; keyHint: string
  urlPlaceholder: string; modelPlaceholder: string; offNote: string
}
const COPY: Record<ProjectCacheModelSlot, SlotCopy> = {
  rerank: {
    title: "Reranker", description: "Cross-encoder that verifies gray-zone semantic matches", providerLabel: "Reranker provider",
    keyLabel: "Reranker API key", keyHint: `Required for OpenRouter and Cohere. ${KEYLESS}`,
    urlPlaceholder: "https://openrouter.ai/api/v1", modelPlaceholder: "mongodb/rerank-3-lite",
    offNote: "Reranking is off for this project. Gray-zone matches rely on the similarity thresholds alone",
  },
  classifier: {
    title: "Volatility classifier", description: "Assigns evergreen, semi-static, dynamic, or real-time lifetimes", providerLabel: "Classifier provider",
    keyLabel: "Classifier API key", keyHint: `Required for OpenRouter. ${KEYLESS}`,
    urlPlaceholder: "https://openrouter.ai", modelPlaceholder: "typesafe/jev-1.14",
    offNote: "Built-in deterministic rules classify this project's queries",
  },
}

type View = { ctrl: ProjectCacheModelsController; slot: ProjectCacheModelSlot; loaded: ProjectCacheModelsResponse; current: ProjectCacheModelOverrides; canWrite: boolean }
const fieldId = (slot: ProjectCacheModelSlot, part: string) => `project-cache-${slot}-${part}`
const backendOf = (current: ProjectCacheModelOverrides, slot: ProjectCacheModelSlot) => (slot === "rerank" ? current.rerank_backend : current.classifier_backend)
const providerOptions = ({ slot, loaded, current }: View): SelectOption[] =>
  slot === "rerank" ? rerankProviderOptions(loaded.system_defaults) : classifierProviderOptions(loaded.system_defaults, current.classifier_backend)

function patchProvider(v: View, value: string) {
  if (v.slot === "rerank") {
    const backend = pickRerankBackend(value)
    if (backend !== undefined) v.ctrl.patchConfig({ rerank_backend: backend })
    return
  }
  const backend = pickClassifierBackend(value)
  if (backend !== undefined) v.ctrl.patchConfig({ classifier_backend: backend })
}

function renderProvider(v: View) {
  const id = fieldId(v.slot, "backend"), label = COPY[v.slot].providerLabel, options = providerOptions(v)
  const value = backendOf(v.current, v.slot) ?? INHERIT
  if (!v.canWrite) {
    return <div className="min-w-0"><p className="fs-label">{label}</p><p className="text-[13px] text-[var(--text)]">{options.find((o) => o.value === value)?.label ?? value}</p></div>
  }
  return (
    <Field id={id} label={label}>
      <Select
        id={id} ariaLabel={label} align="end" value={value} options={options} disabled={v.ctrl.saving}
        renderValue={(selected) => <span className="truncate">{options.find((o) => o.value === selected)?.label ?? selected}</span>}
        onValueChange={(next) => patchProvider(v, next)}
      />
    </Field>
  )
}

function renderPreset(v: View, inheriting: boolean) {
  const common = { id: fieldId(v.slot, "preset"), label: "Preset", disabled: v.ctrl.saving, emptyLabel: inheriting ? "Choose a preset to override" : undefined }
  const hint = inheriting ? "Optional. Picking one overrides the system with that endpoint" : "Optional. Fills the endpoint and model; any edit switches to Custom"
  return v.slot === "rerank"
    ? <CachePresetSelect {...common} hint={hint} presets={RERANK_PRESETS} activePresetId={matchRerankPreset(v.current)} onApply={(p) => v.ctrl.patchConfig(p.patch)} />
    : <CachePresetSelect {...common} hint={hint} presets={CLASSIFIER_PRESETS} activePresetId={matchClassifierPreset(v.current)} onApply={(p) => v.ctrl.patchConfig(p.patch)} />
}

function renderInherited(v: View) {
  return (
    <p className="rounded-md border border-[var(--hairline)] bg-[var(--surface)] px-3 py-2 text-[12px] leading-5 text-[var(--muted)]">
      Using system default: <span className="text-[var(--text)]">{systemDefaultSummary(v.loaded.system_defaults, v.slot)}</span>
    </p>
  )
}

function renderEndpointText(v: View, part: "url" | "model") {
  const copy = COPY[v.slot], key = part === "url" ? (`${v.slot}_base_url` as const) : (`${v.slot}_model` as const)
  const label = part === "url" ? "Endpoint URL" : "Model ID", value = v.current[key] ?? ""
  if (!v.canWrite) {
    return <div className="min-w-0"><p className="fs-label">{label}</p><p className="font-mono text-[12px] break-all text-[var(--text)]">{value || "Server default"}</p></div>
  }
  return (
    <TextField
      id={fieldId(v.slot, part)} label={label} type={part === "url" ? "url" : "text"} mono disabled={v.ctrl.saving}
      placeholder={part === "url" ? copy.urlPlaceholder : copy.modelPlaceholder} value={value}
      error={part === "url" ? (v.ctrl.fieldErrors[`${v.slot}_base_url`] ?? null) : null}
      onChange={(next) => v.ctrl.patchConfig({ [key]: next || null })}
    />
  )
}

function renderKey(v: View) {
  const { ctrl, slot } = v
  if (!v.canWrite) return null
  return (
    <SecretSlot
      id={fieldId(slot, "key")} label={COPY[slot].keyLabel} configured={v.loaded.secrets[`${slot}_configured`]} hint={COPY[slot].keyHint}
      lockedNote={ctrl.canManageKeys ? undefined : LOCKED_KEY_NOTE} value={ctrl.secrets.values[slot]} clear={ctrl.secrets.clear[slot]} disabled={ctrl.saving}
      onChange={(value) => ctrl.updateSecret(slot, { value })} onClearChange={(clear) => ctrl.updateSecret(slot, { clear })}
    />
  )
}

function renderProbe(v: View) {
  const state = v.ctrl.probes[v.slot], testing = state?.status === "testing"
  if (!v.canWrite) return null
  return (
    <div className="mt-auto flex min-w-0 flex-wrap items-center gap-3 border-t border-[var(--hairline)] pt-3">
      <Button type="button" size="form" variant="outline" disabled={v.ctrl.saving || testing} aria-busy={testing || undefined} onClick={() => v.ctrl.testConnection(v.slot)}>
        Test connection
      </Button>
      <CacheTestBadge state={state} />
    </div>
  )
}

function renderBody(v: View) {
  const backend = backendOf(v.current, v.slot)
  if (backend === null) return <>{renderInherited(v)}{v.canWrite && renderPreset(v, true)}</>
  if (!usesEndpoint(v.current, v.slot)) return <p className="text-[12px] leading-5 text-[var(--muted)]">{COPY[v.slot].offNote}</p>
  return (
    <>
      {v.canWrite && renderPreset(v, false)}
      <div className="space-y-4 border-t border-[var(--hairline)] pt-4">
        {renderEndpointText(v, "url")}
        {renderEndpointText(v, "model")}
        {renderKey(v)}
      </div>
      {renderProbe(v)}
    </>
  )
}

/** One overridable cache model: provider choice, the inherited system default, or the project's own endpoint. */
export function ProjectCacheModelCard(props: { ctrl: ProjectCacheModelsController; slot: ProjectCacheModelSlot; canWrite: boolean }) {
  const { ctrl, slot, canWrite } = props
  if (!ctrl.loaded || !ctrl.current) return null
  const v: View = { ctrl, slot, loaded: ctrl.loaded, current: ctrl.current, canWrite }
  const overridden = backendOf(ctrl.current, slot) !== null, copy = COPY[slot]
  return (
    <section aria-label={`${copy.title} override`} className="fs-panel flex h-full min-w-0 flex-col gap-4 p-5">
      <div className="flex items-start justify-between gap-3 border-b border-[var(--hairline)] pb-3">
        <div className="min-w-0">
          <h4 className="fs-section-title">{copy.title}</h4>
          <p className="mt-0.5 text-[12px] text-[var(--muted)]">{copy.description}</p>
        </div>
        <Tag tone={overridden ? "accent" : "neutral"}>{overridden ? "Project override" : "System default"}</Tag>
      </div>
      {renderProvider(v)}
      {renderBody(v)}
    </section>
  )
}
