import type { StorageConfigResponse } from "@/domains/storage"
import { vectorChoices } from "../model/storageCatalog"
import { usesVectorEndpoint, type VectorDraft } from "../model/storageForm"
import type { SystemStorageController } from "../model/useSystemStorageController"
import { StorageChoiceGroup } from "./StorageChoiceGroup"
import { StorageProbeFooter } from "./StorageProbeFooter"
import { VectorEndpointFields } from "./VectorEndpointFields"

interface VectorStoragePanelProps { ctrl: SystemStorageController; draft: VectorDraft; view: StorageConfigResponse["vector"] }

/** Pillar 2: the semantic cache vector store, with adapter-ready engines shown as the roadmap. */
export function VectorStoragePanel({ ctrl, draft, view }: VectorStoragePanelProps) {
  return (
    <section aria-label="Vector storage" className="fs-panel space-y-5 p-5">
      <div className="border-b border-[var(--hairline)] pb-3">
        <h3 className="fs-section-title">Vector storage</h3>
        <p className="mt-0.5 text-[12px] text-[var(--muted)]">Embeddings behind semantic and hybrid cache recall for every project</p>
      </div>
      <StorageChoiceGroup
        label="Engine" name="storage-vector-engine" value={draft.engine} options={vectorChoices(view.available_engines)} disabled={ctrl.busy}
        className="xl:grid-cols-3" onChange={(engine) => ctrl.patch("vector", { engine })}
      />
      {usesVectorEndpoint(draft) && <VectorEndpointFields ctrl={ctrl} draft={draft} view={view} />}
      <StorageProbeFooter label="Test connection" state={ctrl.probes.vector} disabled={ctrl.busy} onTest={() => ctrl.testConnection("vector")} />
    </section>
  )
}
