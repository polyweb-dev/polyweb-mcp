import type { CacheSystemConfigResponse } from "@/domains/cache"
import { isForbidden } from "@/shared/api/conflict"
import type { ScopedResourceState } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { Section } from "@/shared/ui/Section"
import { Tag } from "@/shared/ui/Tag"
import { useSystemCacheInfraController } from "../../model/useSystemCacheInfraController"
import { SystemCacheClassifierAndBudgetsCard } from "./SystemCacheClassifierAndBudgetsCard"
import { SystemCacheEndpointsCard } from "./SystemCacheEndpointsCard"

export interface SystemCacheInfraSectionProps {
  resource: ScopedResourceState<CacheSystemConfigResponse>
  canEditSystem: boolean
  onSaved: () => void
}

function loadErrorNotice(resource: ScopedResourceState<CacheSystemConfigResponse>) {
  if (resource.status !== "error") return null
  if (isForbidden(resource.error)) {
    return (
      <p className="text-[13px] text-[var(--muted)]">
        System cache infrastructure details are visible to system administrators.
      </p>
    )
  }
  return (
    <p role="alert" className="text-[13px] text-[var(--status-danger)]">
      Could not load system cache infrastructure.
    </p>
  )
}

function statusMessages(options: {
  resource: ScopedResourceState<CacheSystemConfigResponse>
  hasLoaded: boolean
  error: string | null
  notice: string | null
}) {
  const { resource, hasLoaded, error, notice } = options
  return (
    <>
      {resource.status === "loading" && !hasLoaded && (
        <p role="status" className="text-[13px] text-[var(--muted)]">
          Loading cache infrastructure…
        </p>
      )}
      {!hasLoaded && loadErrorNotice(resource)}
      {error && (
        <p role="alert" className="text-[13px] text-[var(--status-danger)]">
          {error}
        </p>
      )}
      {notice && (
        <p role="status" className="text-[13px] text-[var(--status-healthy)]">
          {notice}
        </p>
      )}
    </>
  )
}

function infraCards(
  ctrl: ReturnType<typeof useSystemCacheInfraController>,
  canEditSystem: boolean
) {
  const { loaded, current, probes } = ctrl
  if (!loaded || !current) return null
  return (
    <div className="space-y-4">
      <SystemCacheEndpointsCard
        config={current}
        secrets={ctrl.secrets}
        formKey={ctrl.formKey}
        qdrantConfigured={loaded.secrets.qdrantConfigured}
        embeddingConfigured={loaded.secrets.embeddingConfigured}
        rerankConfigured={loaded.secrets.rerankConfigured}
        qdrantCollectionInvalid={ctrl.qdrantCollectionInvalid}
        embeddingDimensionsInvalid={ctrl.embeddingDimensionsInvalid}
        namespaceResetWarning={ctrl.namespaceWarn}
        editable={canEditSystem}
        testingVectorStore={ctrl.testingTargets.has("vector_store")}
        testingEmbedding={ctrl.testingTargets.has("embedding")}
        testingRerank={ctrl.testingTargets.has("rerank")}
        {...(probes.vector_store !== undefined ? { vectorStoreProbe: probes.vector_store } : {})}
        {...(probes.embedding !== undefined ? { embeddingProbe: probes.embedding } : {})}
        {...(probes.rerank !== undefined ? { rerankProbe: probes.rerank } : {})}
        onPatch={ctrl.patchConfig}
        onSecretPatch={ctrl.patchSecrets}
        onFieldValidity={ctrl.setFieldValidity}
        onTestVectorStore={() => void ctrl.runProbe("vector_store")}
        onTestEmbedding={() => void ctrl.runProbe("embedding")}
        onTestRerank={() => void ctrl.runProbe("rerank")}
      />
      <SystemCacheClassifierAndBudgetsCard
        config={current}
        secrets={ctrl.secrets}
        formKey={ctrl.formKey}
        classifierConfigured={loaded.secrets.classifierConfigured}
        editable={canEditSystem}
        testingClassifier={ctrl.testingTargets.has("classifier")}
        {...(probes.classifier !== undefined ? { classifierProbe: probes.classifier } : {})}
        onPatch={ctrl.patchConfig}
        onSecretPatch={ctrl.patchSecrets}
        onFieldValidity={ctrl.setFieldValidity}
        onTestClassifier={() => void ctrl.runProbe("classifier")}
      />
    </div>
  )
}

/**
 * System-wide cache infrastructure editor (vector DB backend, embedding/reranker
 * providers, SystemOne classifier, vault credentials, and capacity budgets).
 */
export function SystemCacheInfraSection({
  resource,
  canEditSystem,
  onSaved,
}: SystemCacheInfraSectionProps) {
  const ctrl = useSystemCacheInfraController({ resource, onSaved })

  return (
    <Section
      title="System cache infrastructure"
      description={
        <span className="inline-flex flex-wrap items-center gap-2">
          <Tag tone="warning">Affects all projects · System admin</Tag>
          <span>
            {canEditSystem
              ? "Shared vector store, embedding/reranking endpoints, and SystemOne classifier"
              : "Managed by a system administrator — contact an admin to change endpoints"}
          </span>
        </span>
      }
      actions={
        canEditSystem && ctrl.isDirty ? (
          <div className="flex items-center gap-2">
            <Button type="button" size="sm" variant="outline" disabled={ctrl.saving} onClick={ctrl.reset}>
              Discard
            </Button>
            <Button
              type="button"
              size="sm"
              disabled={ctrl.saving || ctrl.hasValidationErrors}
              onClick={() => void ctrl.save()}
            >
              {ctrl.saving ? "Saving…" : "Save infrastructure"}
            </Button>
          </div>
        ) : undefined
      }
    >
      {statusMessages({
        resource,
        hasLoaded: ctrl.loaded !== null,
        error: ctrl.error,
        notice: ctrl.notice,
      })}

      {infraCards(ctrl, canEditSystem)}
    </Section>
  )
}
