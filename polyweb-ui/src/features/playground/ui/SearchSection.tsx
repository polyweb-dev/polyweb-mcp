import { parseCacheOnlyMissMessage } from "@/shared/lib/cacheProvenance"
import type { RenderTraceDetails } from "../model/traceDetailsSlot"
import type { PlaygroundController } from "../model/usePlaygroundController"
import { ErrorFixLinks } from "./ErrorFixLinks"
import { FetchErrorBanner } from "./FetchErrorBanner"
import { isNoProviderConfigured } from "./noProviderConfigured"
import { ProviderSetupNotice } from "./ProviderSetupNotice"
import { SystemDisabledProvidersNotice } from "./SystemDisabledProvidersNotice"
import { pinnedProviderName } from "./setupGuidance"
import { SearchComposer } from "./SearchComposer"
import { SearchResults } from "./SearchResults"

interface SearchSectionProps {
  controller: PlaygroundController
  renderTraceDetails: RenderTraceDetails
}

/** Search panel: fixed composer position, error banner, results. */
export function SearchSection({ controller, renderTraceDetails }: SearchSectionProps) {
  return (
    <>
      <div
        data-testid="search-layout"
        data-state="docked"
        className="top-docked w-full"
      >
        <SearchComposer controller={controller} />
      </div>

      <SystemDisabledProvidersNotice providers={controller.systemDisabledProviders} canEditSystem={controller.canEditSystem} />
      {controller.noProviderForMode && controller.systemDisabledProviders.length === 0 && (
        <ProviderSetupNotice projectId={controller.projectId} providerName={pinnedProviderName(controller)} />
      )}

      {controller.searchError !== null &&
        (isNoProviderConfigured(controller.searchError) ? (
          <ProviderSetupNotice projectId={controller.projectId} providerName={pinnedProviderName(controller)} />
        ) : parseCacheOnlyMissMessage(controller.searchError) !== null ? (
          <FetchErrorBanner error={controller.searchError} />
        ) : (
          <div className="space-y-1.5">
            <p role="alert" className="text-[13px]" style={{ color: "var(--status-danger)" }}>
              {controller.searchError}
            </p>
            <ErrorFixLinks error={controller.searchError} projectId={controller.projectId} />
          </div>
        ))}

      {/* Widescreen Results Layout: Results List + Inspector Pane */}
      {controller.activeSearch && (
        <SearchResults
          controller={controller}
          result={controller.activeSearch}
          renderTraceDetails={renderTraceDetails}
        />
      )}
    </>
  )
}
