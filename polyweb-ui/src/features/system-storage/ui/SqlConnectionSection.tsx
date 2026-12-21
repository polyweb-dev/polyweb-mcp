import { SecretInput } from "@/shared/ui/SecretInput"
import { TextField } from "@/shared/ui/TextField"
import { DEPLOYMENT_LABELS, SQL_INPUT_LABELS } from "../model/storageCatalog"
import { usesDsn, type SqlDraft } from "../model/storageForm"
import type { SystemStorageController } from "../model/useSystemStorageController"
import { PrivateEndpointNotice } from "./PrivateEndpointNotice"
import { SqlConnectionFields } from "./SqlConnectionFields"
import { StorageToggle } from "./StorageToggle"

interface SqlConnectionSectionProps { ctrl: SystemStorageController; draft: SqlDraft; passwordConfigured: boolean }

const DSN_HINT = "Parsed on save into the fields; the password moves to the vault and is never shown again"

/** Where the database lives: a SQLite file path, or a server reached by fields or by a pasted connection URL. */
export function SqlConnectionSection({ ctrl, draft, passwordConfigured }: SqlConnectionSectionProps) {
  const patch = (change: Partial<SqlDraft>) => ctrl.patch("sql", change)
  if (draft.engine === "sqlite") {
    return (
      <TextField id="storage-sql-database" label="Database file" type="text" mono disabled={ctrl.busy} value={draft.database} error={ctrl.errors.sql.database}
        hint="Relative paths resolve from the Polyweb data directory" placeholder="polyweb.db"
        onChange={(database) => patch({ database })} onBlur={() => ctrl.touch("sql", "database")} />
    )
  }
  const dsn = usesDsn(draft)
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap gap-6">
        <StorageToggle label="Deployment" labels={DEPLOYMENT_LABELS} value={draft.deployment_mode} disabled={ctrl.busy} onChange={(deployment_mode) => patch({ deployment_mode })} />
        <StorageToggle label="Connect with" labels={SQL_INPUT_LABELS} value={draft.input_mode} disabled={ctrl.busy} onChange={(input_mode) => patch({ input_mode })} />
      </div>
      {!ctrl.allowPrivateEndpoints && draft.deployment_mode === "local" && <PrivateEndpointNotice />}
      {dsn ? (
        <SecretInput id="storage-sql-dsn" label="Connection URL" value={draft.dsn} disabled={ctrl.busy} error={ctrl.errors.sql.dsn} hint={DSN_HINT}
          placeholder="postgresql://user:password@host:5432/polyweb?sslmode=require" onChange={(value) => patch({ dsn: value })} onBlur={() => ctrl.touch("sql", "dsn")} />
      ) : <SqlConnectionFields ctrl={ctrl} draft={draft} passwordConfigured={passwordConfigured} />}
    </div>
  )
}
