import type { RenderTraceDetails } from "../model/traceDetailsSlot"
import type { PlaygroundController } from "../model/usePlaygroundController"
import { FetchComposer } from "./FetchComposer"
import { ErrorFixLinks } from "./ErrorFixLinks"
import { FetchErrorBanner } from "./FetchErrorBanner"
import { FetchResult } from "./FetchResult"
import { isNoProviderConfigured } from "./noProviderConfigured"
import { ProviderSetupNotice } from "./ProviderSetupNotice"
import { pinnedProviderName } from "./setupGuidance"

interface FetchSectionProps {
  controller: PlaygroundController
  renderTraceDetails?: RenderTraceDetails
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
      {controller.noProviderForMode && <ProviderSetupNotice projectId={controller.projectId} providerName={pinnedProviderName(controller)} />}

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
          onLoadNextPage={
            controller.activeFetch.providerMetadata?.nextCursor
              ? (cursor) => void controller.handleLoadNextPage(cursor)
              : undefined
          }
          nextPageDisabled={controller.isFetching || controller.isSearching || controller.scSubmitBlocked}
        />
      )}
    </>
  )
}
