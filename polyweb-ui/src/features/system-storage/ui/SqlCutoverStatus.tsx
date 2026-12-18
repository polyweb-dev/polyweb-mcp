import type { SqlEngine } from "@/domains/storage"
import { SQL_ENGINE_CHOICES } from "../model/storageCatalog"
import { StorageNotice } from "./StorageNotice"

interface SqlCutoverStatusProps {
  draftEngine: SqlEngine
  activeEngine: SqlEngine
  configuredEngine: SqlEngine
  restartRequired: boolean
  redactedDsn: string
}

const engineName = (engine: SqlEngine): string => SQL_ENGINE_CHOICES.find((c) => c.value === engine)?.label ?? engine

/** The saved connection (password scrubbed) and any pending restart before Polyweb switches databases. */
export function SqlCutoverStatus({ draftEngine, activeEngine, configuredEngine, restartRequired, redactedDsn }: SqlCutoverStatusProps) {
  const pending = !restartRequired && draftEngine !== activeEngine
  return (
    <div className="space-y-3">
      <div className="flex min-w-0 flex-wrap items-center gap-2 text-[12px]">
        <span className="text-[var(--muted)]">Saved connection</span>
        <code className="min-w-0 break-all font-mono text-[var(--text)]">{redactedDsn}</code>
      </div>
      {restartRequired && (
        <StorageNotice>Restart required. Polyweb still runs on {engineName(activeEngine)}; restart it to cut over to {engineName(configuredEngine)}</StorageNotice>
      )}
      {pending && (
        <StorageNotice>Saving makes {engineName(draftEngine)} the configured database. Polyweb keeps running on {engineName(activeEngine)} until it restarts</StorageNotice>
      )}
    </div>
  )
}
