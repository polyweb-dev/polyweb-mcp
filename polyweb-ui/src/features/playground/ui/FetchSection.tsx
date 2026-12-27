import type { RenderTraceDetails } from "../model/traceDetailsSlot"
import type { PlaygroundController } from "../model/usePlaygroundController"
import { FetchComposer } from "./FetchComposer"
import { ErrorFixLinks } from "./ErrorFixLinks"
import { FetchErrorBanner } from "./FetchErrorBanner"
import { FetchResult } from "./FetchResult"
import { isNoProviderConfigured } from "./noProviderConfigured"
import { ProviderSetupNotice } from "./ProviderSetupNotice"
import { SystemDisabledProvidersNotice } from "./SystemDisabledProvidersNotice"
import { pinnedProviderName } from "./setupGuidance"

interface FetchSectionProps {
  controller: PlaygroundController
  renderTraceDetails?: RenderTraceDetails
}

function fetchNextPageHandler(controller: PlaygroundController): ((cursor: string) => void) | undefined {
  const active = controller.activeFetch
  const compatible = controller.selectedProviderId === "auto" || controller.selectedProviderId === "scrapecreators"
  if (!active || active.providerId !== "scrapecreators" || !compatible || !active.providerMetadata?.nextCursor) {
    return undefined
  }
  return (cursor) => void controller.handleLoadNextPage(cursor)
}

/** Fetch panel: fixed composer position, error banner, document. */
export function FetchSection({ controller, renderTraceDetails }: FetchSectionProps) {
  return (
    <>
      <div
        data-testid="fetch-layout"
        data-state="docked"
        className="top-docked w-full"
      >
        <FetchComposer controller={controller} />
      </div>
      <SystemDisabledProvidersNotice providers={controller.systemDisabledProviders} canEditSystem={controller.canEditSystem} />
      {controller.noProviderForMode && controller.systemDisabledProviders.length === 0 && (
        <ProviderSetupNotice projectId={controller.projectId} providerName={pinnedProviderName(controller)} />
      )}

      {controller.fetchError !== null &&
        (isNoProviderConfigured(controller.fetchError) ? (
          <ProviderSetupNotice projectId={controller.projectId} providerName={pinnedProviderName(controller)} />
        ) : (
          <div className="space-y-2">
            <FetchErrorBanner error={controller.fetchError} />
            <ErrorFixLinks error={controller.fetchError} projectId={controller.projectId} />
          </div>
        ))}

      {/* Fetch result — Widescreen 2-column layout */}
      {controller.activeFetch && (
        <FetchResult
          result={controller.activeFetch}
          copied={controller.copied}
          onCopy={controller.copyToClipboard}
          renderTraceDetails={renderTraceDetails}
          onLoadNextPage={fetchNextPageHandler(controller)}
          nextPageDisabled={controller.isFetching || controller.isSearching || controller.scSubmitBlocked}
        />
      )}
    </>
  )
}
