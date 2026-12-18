/** Choice catalogs and probe readouts for System > Storage, kept out of the components. */
import { formatMs } from "@/domains/cache"
import type { DeploymentMode, SqlEngine, StorageProbeState, StorageTestResponse } from "@/domains/storage"
import { readableMessage } from "@/shared/lib/readableMessage"
import type { SelectOption } from "@/shared/ui/select"

export interface ChoiceOption<T extends string = string> { value: T; label: string; description: string; badge?: string; disabled?: boolean }
export type FactTone = "success" | "warning" | "danger" | "neutral"
export interface ProbeFact { label: string; value: string; tone?: FactTone; mono?: boolean }

export const PILLAR_TABS = [
  { value: "sql", label: "SQL database" },
] as const

export const SQL_ENGINE_CHOICES: readonly ChoiceOption<SqlEngine>[] = [
  { value: "sqlite", label: "Embedded SQLite", description: "One database file on this host. No server to run", badge: "Default" },
  { value: "postgresql", label: "PostgreSQL", description: "Your own server, Amazon RDS, Neon, or Supabase" },
  { value: "mysql", label: "MySQL / MariaDB", description: "Your own server or a managed cloud instance" },
]

export const DEPLOYMENT_LABELS: Record<DeploymentMode, string> = { local: "Local", cloud: "Cloud" }
export const SQL_INPUT_LABELS = { fields: "Connection fields", dsn: "Connection URL" } as const

export const SSL_MODE_OPTIONS: SelectOption[] = [
  { value: "disable", label: "Disable", description: "No TLS" },
  { value: "prefer", label: "Prefer", description: "TLS when the server offers it" },
  { value: "require", label: "Require", description: "TLS without certificate checks" },
  { value: "verify-ca", label: "Verify CA", description: "TLS with a trusted certificate authority" },
  { value: "verify-full", label: "Verify full", description: "TLS with CA and hostname checks" },
]
export const DEFAULT_PORTS: Record<SqlEngine, string> = { sqlite: "", postgresql: "5432", mysql: "3306" }

const flag = (value: boolean | null, yes: string, no: string, warnOnly = false): Pick<ProbeFact, "value" | "tone"> | null =>
  value === null ? null : { value: value ? yes : no, tone: value ? "success" : warnOnly ? "warning" : "danger" }

const schemaFact = (d: StorageTestResponse["details"]): ProbeFact | null =>
  d.alembic_head === null ? null : { label: "Schema", value: `${d.alembic_revision ?? "unversioned"} (head ${d.alembic_head})`, tone: d.schema_compatible ? "success" : "warning", mono: true }

function sqlFacts(d: StorageTestResponse["details"]): Array<ProbeFact | null> {
  const reached = d.reachable !== false
  const reach = flag(d.reachable, "Reachable", "Unreachable"), perms = reached ? flag(d.permissions_ok, "Granted", "Missing") : null
  const restart = flag(d.restart_required === null ? null : !d.restart_required, "Not needed", "Restart to cut over", true)
  return [
    reach && { label: "Connection", ...reach }, perms && { label: "Schema permissions", ...perms }, reached ? schemaFact(d) : null,
    d.server_version === null ? null : { label: "Server version", value: d.server_version, mono: true }, restart && { label: "Restart", ...restart },
  ]
}

/** Readable facts of one probe result, skipping fields the pillar does not report. */
export function probeFacts(result: StorageTestResponse): ProbeFact[] {
  return sqlFacts(result.details).filter((row): row is ProbeFact => row !== null)
}

export interface ProbeSummary { tag: string | null; tone: FactTone; text: string; failed: boolean }
const PROBE_FAILED = "Connection test failed"
/** One-line verdict of a probe: the tag, its tone, and the latency or a short readable error beside it (never a raw JSON dump). */
export function probeSummary(state: StorageProbeState | undefined): ProbeSummary | null {
  if (state === undefined) return null
  if (state.status === "testing") return { tag: null, tone: "neutral", text: "Testing…", failed: false }
  if (state.status === "error") return { tag: "Failed", tone: "danger", text: readableMessage(state.message, PROBE_FAILED), failed: true }
  const { result } = state
  if (result.ok) return { tag: "Connected", tone: "success", text: [formatMs(result.latency_ms), readableMessage(result.details.detail, "")].filter(Boolean).join(", "), failed: false }
  return { tag: "Failed", tone: "danger", text: readableMessage(result.error ?? result.details.detail, PROBE_FAILED), failed: true }
}
