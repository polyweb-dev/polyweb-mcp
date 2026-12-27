import { Plus } from "lucide-react"
import { credentialProviderTypes, providerIdentity, providerTypeName, supportsKeyless } from "@/domains/providers"
import { keyServesCalls } from "@/domains/vault"
import { Button } from "@/shared/ui/button"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { Section } from "@/shared/ui/Section"
import { Tag } from "@/shared/ui/Tag"
import type { VaultRow } from "./vaultTableTypes"

/**
 * Every provider without a key of yours, each one click from the add dialog
 * with the provider already chosen. Nothing is hidden behind a provider
 * dropdown, so the full catalog is visible at a glance.
 */
export function ProvidersWithoutKeys({ rows, disabledProviders, onAdd }: {
  rows: readonly VaultRow[]
  disabledProviders?: ReadonlySet<string>
  onAdd: (provider: string) => void
}) {
  // A balance-only key (an unpaired Parallel OAuth key) serves no calls, so it does not count as having that provider.
  const owned = new Set(rows.filter((row) => keyServesCalls(row.key)).map((row) => row.key.provider_type))
  const missing = credentialProviderTypes()
    .filter((type) => !owned.has(type))
    .sort((a, b) => providerTypeName(a).localeCompare(providerTypeName(b)))
  if (missing.length === 0) return null
  return (
    <Section title={rows.length === 0 ? "Add your first provider key" : "Add a provider key"}>
      <div className="fs-panel overflow-hidden">
        <table aria-label="Providers without a key" className="fs-table">
          <tbody>
            {missing.map((type) => (
              <tr key={type} className="h-[48px]">
                <td>
                  <div className="flex items-center gap-3">
                    <ProviderBadge providerId={providerIdentity(type).id} name={providerTypeName(type)} logoClassName="size-4" />
                    {supportsKeyless(type) && <Tag>Free tier available</Tag>}
                    {disabledProviders?.has(type) && <Tag tone="warning">Disabled by system</Tag>}
                  </div>
                </td>
                <td className="w-32 text-right">
                  <Button variant="ghost" size="sm" aria-label={`Add ${providerTypeName(type)} key`} onClick={() => onAdd(type)}>
                    <Plus aria-hidden="true" className="size-3.5" />Add
                  </Button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Section>
  )
}
