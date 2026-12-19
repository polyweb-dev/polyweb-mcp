/** Choice catalogs for System > Storage, kept out of the components. */
import type { SqlEngine } from "@/domains/storage"

export interface ChoiceOption<T extends string = string> { value: T; label: string; description: string; badge?: string; disabled?: boolean }

export const PILLAR_TABS = [
  { value: "sql", label: "SQL database" },
] as const

export const SQL_ENGINE_CHOICES: readonly ChoiceOption<SqlEngine>[] = [
  { value: "sqlite", label: "Embedded SQLite", description: "One database file on this host. No server to run", badge: "Default" },
  { value: "postgresql", label: "PostgreSQL", description: "Your own server, Amazon RDS, Neon, or Supabase", badge: "Coming soon", disabled: true },
  { value: "mysql", label: "MySQL / MariaDB", description: "Your own server or a managed cloud instance", badge: "Coming soon", disabled: true },
]
