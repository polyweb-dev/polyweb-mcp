import { Tag } from "@/shared/ui/Tag"
import { offersBalance } from "./balanceRows"
import type { VaultRow } from "./vaultTableTypes"

/** The balance connection of an API key row: connected, not connected, or needing attention. */
export function BalanceTag({ row }: { row: VaultRow }) {
  if (!offersBalance(row)) return null
  const status = row.balance?.oauth
  if (status === "connected") return <Tag tone="success">Balance connected</Tag>
  if (!row.balance || status === "disconnected") return <Tag>Balance not connected</Tag>
  return <Tag tone="warning">Balance: {status === "refresh_failed" ? "refresh failed" : status ?? "status unavailable"}</Tag>
}
