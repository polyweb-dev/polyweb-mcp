import { NumericField } from "@/shared/ui/NumericField"
import { TextField } from "@/shared/ui/TextField"
import { SQL_ENGINE_CHOICES } from "../model/storageCatalog"
import { switchSqlEngine, type SqlDraft } from "../model/storageForm"
import type { SystemStorageController } from "../model/useSystemStorageController"
import { StorageChoiceGroup } from "./StorageChoiceGroup"

interface SqlStoragePanelProps { ctrl: SystemStorageController; draft: SqlDraft }

/** Pillar 1: the primary relational database (SQLite, PostgreSQL, MySQL/MariaDB). */
export function SqlStoragePanel({ ctrl, draft }: SqlStoragePanelProps) {
  const errors = ctrl.errors.sql, patch = (change: Partial<SqlDraft>) => ctrl.patch("sql", change)
  const sqlite = draft.engine === "sqlite"
  return (
    <section aria-label="SQL database" className="fs-panel space-y-5 p-5">
      <div className="border-b border-[var(--hairline)] pb-3">
        <h3 className="fs-section-title">Primary database</h3>
        <p className="mt-0.5 text-[12px] text-[var(--muted)]">Projects, members, API keys, quotas, and audit history for this installation</p>
      </div>
      <StorageChoiceGroup label="Engine" name="storage-sql-engine" value={draft.engine} options={SQL_ENGINE_CHOICES} disabled={ctrl.busy} className="xl:grid-cols-3" onChange={(engine) => patch(switchSqlEngine(draft, engine))} />
      <TextField
        id="storage-sql-database" label={sqlite ? "Database file" : "Database"} type="text" mono disabled={ctrl.busy}
        value={draft.database} error={errors.database}
        hint={sqlite ? "Relative paths resolve from the Polyweb data directory" : undefined}
        placeholder={sqlite ? "polyweb.db" : "polyweb"} onChange={(database) => patch({ database })}
      />
      <div className="grid grid-cols-1 gap-4 border-t border-[var(--hairline)] pt-4 xl:grid-cols-2">
        <NumericField id="storage-sql-pool" label="Pool size" hint="1–200 open connections" min={1} step={1} value={draft.pool_size} disabled={ctrl.busy} error={errors.pool_size} onChange={(pool_size) => patch({ pool_size })} />
        <NumericField id="storage-sql-timeout" label="Connect timeout (s)" hint="1–120 seconds before a connection attempt fails" min={1} step={1} value={draft.connect_timeout_seconds} disabled={ctrl.busy} error={errors.connect_timeout_seconds} onChange={(connect_timeout_seconds) => patch({ connect_timeout_seconds })} />
      </div>
    </section>
  )
}
