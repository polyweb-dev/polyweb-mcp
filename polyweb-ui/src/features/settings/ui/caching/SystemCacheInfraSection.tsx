import type { CacheSystemConfigResponse } from "@/domains/cache"
import type { ScopedResourceState } from "@/shared/lib/useScopedResource"
import { Button } from "@/shared/ui/button"
import { Section } from "@/shared/ui/Section"
import { Tag } from "@/shared/ui/Tag"
import { useSystemCacheInfraController } from "../../model/useSystemCacheInfraController"
import { SystemClassifierCard } from "./SystemClassifierCard"
import { SystemModelsCard } from "./SystemModelsCard"
import { SystemVectorStoreCard } from "./SystemVectorStoreCard"

export interface SystemCacheInfraSectionProps {
  resource: ScopedResourceState<CacheSystemConfigResponse>
  canEditSystem: boolean
  onSaved: () => void
}

function statusMessages(options: {
  status: ScopedResourceState<CacheSystemConfigResponse>["status"]
  hasLoaded: boolean
  error: string | null
  notice: string | null
}) {
  const { status, hasLoaded, error, notice } = options
  return (
    <>
      {status === "loading" && !hasLoaded && (
        <p role="status" className="text-[13px] text-[var(--muted)]">
          Loading cache infrastructure…
        </p>
      )}
      {status === "error" && !hasLoaded && (
        <p className="text-[13px] text-[var(--muted)]">
          System cache infrastructure details are visible to system administrators.
        </p>
      )}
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
      <SystemVectorStoreCard
        config={current}
        secrets={ctrl.secrets}
        qdrantConfigured={loaded.secrets.qdrantConfigured}
        editable={canEditSystem}
        testing={ctrl.testingTarget === "vector_store"}
        {...(probes.vector_store !== undefined ? { probeResult: probes.vector_store } : {})}
        onPatch={ctrl.patchConfig}
        onSecretPatch={ctrl.patchSecrets}
        onTest={() => void ctrl.runProbe("vector_store")}
      />
      <SystemModelsCard
        config={current}
        secrets={ctrl.secrets}
        embeddingConfigured={loaded.secrets.embeddingConfigured}
        rerankConfigured={loaded.secrets.rerankConfigured}
        namespaceResetWarning={ctrl.namespaceWarn}
        editable={canEditSystem}
        testingEmbedding={ctrl.testingTarget === "embedding"}
        testingRerank={ctrl.testingTarget === "rerank"}
        {...(probes.embedding !== undefined ? { embeddingProbe: probes.embedding } : {})}
        {...(probes.rerank !== undefined ? { rerankProbe: probes.rerank } : {})}
        onPatch={ctrl.patchConfig}
        onSecretPatch={ctrl.patchSecrets}
        onTestEmbedding={() => void ctrl.runProbe("embedding")}
        onTestRerank={() => void ctrl.runProbe("rerank")}
      />
      <SystemClassifierCard
        config={current}
        secrets={ctrl.secrets}
        classifierConfigured={loaded.secrets.classifierConfigured}
        editable={canEditSystem}
        testingClassifier={ctrl.testingTarget === "classifier"}
        {...(probes.classifier !== undefined ? { classifierProbe: probes.classifier } : {})}
        onPatch={ctrl.patchConfig}
        onSecretPatch={ctrl.patchSecrets}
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
            <Button type="button" size="sm" disabled={ctrl.saving} onClick={() => void ctrl.save()}>
              {ctrl.saving ? "Saving…" : "Save infrastructure"}
            </Button>
          </div>
        ) : undefined
      }
    >
      {statusMessages({
        status: resource.status,
        hasLoaded: ctrl.loaded !== null,
        error: ctrl.error,
        notice: ctrl.notice,
      })}

      {infraCards(ctrl, canEditSystem)}
    </Section>
  )
}
