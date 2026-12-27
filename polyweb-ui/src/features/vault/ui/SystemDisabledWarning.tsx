import { Link } from "react-router"
import { providerTypeName } from "@/domains/providers"

/** Non-blocking banner shown in vault dialogs when a provider is globally off in Provider catalog. */
export function SystemDisabledWarning({ provider, canEditSystem }: { provider: string; canEditSystem: boolean }) {
  return (
    <div
      role="status"
      className="rounded border border-[color-mix(in_srgb,var(--status-warning)_40%,transparent)] bg-[var(--raised)] px-3 py-2 text-[12px] text-[var(--status-warning)]"
    >
      {providerTypeName(provider)} is disabled in Provider catalog and will not serve calls until turned on.
      {canEditSystem && (
        <>
          {" "}
          <Link to="/system/providers" className="text-[var(--signal)] underline">
            Turn on in System Providers
          </Link>
        </>
      )}
    </div>
  )
}
