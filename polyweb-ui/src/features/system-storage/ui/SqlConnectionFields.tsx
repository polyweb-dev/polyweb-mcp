import { SQL_SSL_MODES } from "@/domains/storage"
import { TextField } from "@/shared/ui/TextField"
import { DEFAULT_PORTS, SSL_MODE_OPTIONS } from "../model/storageCatalog"
import type { SqlDraft } from "../model/storageForm"
import type { SystemStorageController } from "../model/useSystemStorageController"
import { StorageSecretSlot } from "./StorageSecretSlot"
import { StorageSelect } from "./StorageSelect"

interface SqlConnectionFieldsProps { ctrl: SystemStorageController; draft: SqlDraft; passwordConfigured: boolean }

/** Structured server connection: host, port, database, account, vault password, and TLS mode. */
export function SqlConnectionFields({ ctrl, draft, passwordConfigured }: SqlConnectionFieldsProps) {
  const errors = ctrl.errors.sql, patch = (change: Partial<SqlDraft>) => ctrl.patch("sql", change)
  const cloud = draft.deployment_mode === "cloud"
  return (
    <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
      <TextField id="storage-sql-host" label="Host" type="text" mono disabled={ctrl.busy} value={draft.host} error={errors.host}
        placeholder={cloud ? "db.example.rds.amazonaws.com" : "localhost"} onChange={(host) => patch({ host })} />
      <TextField id="storage-sql-port" label="Port" type="number" disabled={ctrl.busy} value={draft.port} error={errors.port}
        placeholder={DEFAULT_PORTS[draft.engine]} min={1} max={65_535} onChange={(port) => patch({ port })} />
      <TextField id="storage-sql-database" label="Database" type="text" mono disabled={ctrl.busy} value={draft.database} error={errors.database}
        placeholder="polyweb" onChange={(database) => patch({ database })} />
      <TextField id="storage-sql-username" label="Username" type="text" mono disabled={ctrl.busy} value={draft.username} autoComplete="off"
        placeholder="polyweb" onChange={(username) => patch({ username })} />
      <StorageSecretSlot
        id="storage-sql-password" label="Password" noun="password" configured={passwordConfigured} value={draft.password} clear={draft.clear_password}
        disabled={ctrl.busy} hint="Kept encrypted in the vault and never shown again"
        onChange={(password) => patch({ password })} onClearChange={(clear_password) => patch({ clear_password, password: "" })}
      />
      <StorageSelect id="storage-sql-ssl" label="SSL/TLS mode" value={draft.ssl_mode} options={SSL_MODE_OPTIONS} allowed={SQL_SSL_MODES}
        disabled={ctrl.busy} onChange={(ssl_mode) => patch({ ssl_mode })} />
    </div>
  )
}
