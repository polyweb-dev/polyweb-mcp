import { LinkButton } from "@/shared/ui/LinkButton"

/** Capacity limits and the expired-entry sweep stay on the Cache page; this card points there. */
export function StorageMaintenanceCard({ cachePath }: { cachePath: string }) {
  return (
    <section aria-label="Capacity and maintenance" className="fs-panel flex flex-wrap items-center justify-between gap-4 p-5">
      <div className="min-w-0 space-y-1">
        <h3 className="fs-section-title">Capacity & maintenance</h3>
        <p className="text-[12px] text-[var(--muted)]">Cache size limits, lookup timeouts, and the expired-entry sweep across all projects</p>
      </div>
      <LinkButton to={cachePath}>Open cache maintenance</LinkButton>
    </section>
  )
}
