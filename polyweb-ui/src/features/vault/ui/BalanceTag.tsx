import type { VaultOAuthStatus } from "@/domains/vault"
import { Tag } from "@/shared/ui/Tag"
import { offersBalance } from "../model/balanceRows"
import type { VaultRow } from "./vaultTableTypes"

const LABELS: Record<VaultOAuthStatus["status"], { text: string; tone?: "success" | "warning" }> = {
  connected: { text: "Balance connected", tone: "success" },
  disconnected: { text: "Balance not connected" },
  pending: { text: "Balance: pending", tone: "warning" },
  refresh_failed: { text: "Balance: refresh failed", tone: "warning" },
}

/** The balance connection of an API key row: connected, not connected, or needing attention. */
export function BalanceTag({ row }: { row: VaultRow }) {
  if (!offersBalance(row)) return null
  if (!row.balance) return <Tag>Balance not connected</Tag>
  const label = row.balance.oauth ? LABELS[row.balance.oauth] : { text: "Balance: status unavailable", tone: "warning" as const }
  return label.tone ? <Tag tone={label.tone}>{label.text}</Tag> : <Tag>{label.text}</Tag>
}
