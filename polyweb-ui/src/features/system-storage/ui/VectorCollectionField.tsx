import type { StorageConfigResponse } from "@/domains/storage"
import { Field } from "@/shared/ui/Field"
import { previewCollection, type VectorDraft } from "../model/storageForm"
import type { SystemStorageController } from "../model/useSystemStorageController"

interface VectorCollectionFieldProps { ctrl: SystemStorageController; draft: VectorDraft; view: StorageConfigResponse["vector"] }

const ID = "storage-vector-collection"

/** Base collection name with a live preview of the embedding-fingerprint suffix Polyweb appends. */
export function VectorCollectionField({ ctrl, draft, view }: VectorCollectionFieldProps) {
  const error = ctrl.errors.vector.collection_name
  const preview = previewCollection(view.collection_name, draft.collection_name, view.effective_collection_name)
  const hint = preview === null
    ? "Suffixed automatically with the active embedding fingerprint"
    : <>Effective collection: <span className="break-all font-mono text-[var(--text)]">{preview}</span></>
  return (
    <Field id={ID} label="Collection name" error={error} hint={hint}>
      <input
        id={ID} type="text" disabled={ctrl.busy} placeholder="polyweb_semantic_cache" value={draft.collection_name}
        aria-describedby={error ? `${ID}-error` : `${ID}-hint`} aria-invalid={error ? true : undefined}
        onChange={(event) => ctrl.patch("vector", { collection_name: event.target.value })} onBlur={() => ctrl.touch("vector", "collection_name")} className="fs-input font-mono text-[12px]"
      />
    </Field>
  )
}
