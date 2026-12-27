import { Link } from "react-router"
import type { ProviderIdentity } from "@/domains/providers"

/** Explains why pooled providers are hidden from the Playground picker when globally off. */
export function SystemDisabledProvidersNotice({
  providers,
  canEditSystem,
}: {
  providers: readonly ProviderIdentity[]
  canEditSystem: boolean
}) {
  if (providers.length === 0) return null
  const names = providers.map((provider) => provider.name).join(", ")
  const verb = providers.length === 1 ? "is" : "are"
  return (
    <p
      role="status"
      data-testid="playground-system-disabled-notice"
      className="rounded border border-[var(--border-subtle)] bg-[var(--raised)] px-3 py-2 text-[12px] text-[var(--muted)]"
    >
      {names} {verb} turned off in Provider catalog and hidden from the provider picker.
      {canEditSystem && (
        <>
          {" "}
          <Link to="/system/providers" className="text-[var(--signal)] hover:underline">
            Turn on in System Providers
          </Link>
        </>
      )}
    </p>
  )
}
