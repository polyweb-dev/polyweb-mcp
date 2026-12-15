import { providerIdentity, supportedOperationsOf, supportsKeyless } from "@/domains/providers"
import type { ProviderTypeView } from "@/domains/providers"
import { Button } from "@/shared/ui/button"
import { ProviderBadge } from "@/shared/ui/ProviderBadge"
import { Section } from "@/shared/ui/Section"
import { Tag } from "@/shared/ui/Tag"

/**
 * One line on what setting up a provider gives the project: what the system
 * admin has enabled for it, or its catalog operations when the view has none.
 */
function offerText(provider: ProviderTypeView): string {
  const enabled = provider.systemEnabledOperations
  const operations: readonly string[] = enabled.length > 0 ? enabled : supportedOperationsOf(provider.providerType)
  if (operations.includes("search") && operations.includes("fetch")) return "Search and fetch"
  return operations.includes("fetch") ? "Fetch only" : "Search only"
}

/** Free (keyless) providers first, so a new project can start without a key. */
function sortProviders(providers: readonly ProviderTypeView[]): ProviderTypeView[] {
  return [...providers].sort((a, b) =>
    Number(supportsKeyless(b.providerType)) - Number(supportsKeyless(a.providerType)) || a.name.localeCompare(b.name))
}

/**
 * Providers this project can add but has not set up yet.
 *
 * Each row says what the provider offers and whether it has a free tier, and
 * opens the setup panel. Without ownership the row explains who can add it.
 */
export function ProvidersWithoutCapacity({ providers, isOwner, onAdd }: {
  providers: readonly ProviderTypeView[]
  isOwner: boolean
  onAdd: (provider: string) => void
}) {
  if (providers.length === 0) return null
  return <Section title="Add a provider">
    <div className="fs-panel overflow-x-auto">
      <table aria-label="Add a provider" className="fs-table">
        <tbody>
          {sortProviders(providers).map((provider) => <tr key={provider.providerType} className="h-[52px]">
            <td>
              <div className="flex items-center gap-3">
                <ProviderBadge providerId={providerIdentity(provider.providerType).id} name={provider.name} logoClassName="size-4" />
                {supportsKeyless(provider.providerType) && <Tag>Free tier, no key needed</Tag>}
              </div>
            </td>
            <td className="text-[var(--muted)]">{offerText(provider)}</td>
            <td className="text-right">{isOwner
              ? <Button variant="outline" size="sm" aria-label={`Set up ${provider.name}`} onClick={() => onAdd(provider.providerType)}>Set up</Button>
              : <span className="text-[var(--muted)]">The provider owner can set this up</span>}</td>
          </tr>)}
        </tbody>
      </table>
    </div>
  </Section>
}
