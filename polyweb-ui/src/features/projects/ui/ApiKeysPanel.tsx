import type { ProjectApiKeysController } from "../model/useProjectApiKeysController"
import { ApiKeysTable } from "./ApiKeysTable"
import { LoadingRows } from "@/shared/ui/LoadingRows"

/** The key list of the API keys page in its load state: loading, failed or the table. */
export function ApiKeysPanel({ controller, archived }: { controller: ProjectApiKeysController; archived: boolean }) {
  const { keys } = controller
  if (keys.status === "loading") {
    return (
      <LoadingRows label="Loading API keys…" />
    )
  }
  if (keys.status === "error") {
    return (
      <p role="alert" className="text-[13px] text-[var(--muted)]">
        The API key list could not be loaded.
      </p>
    )
  }
  return <ApiKeysTable keys={keys.data} controller={controller} archived={archived} />
}
