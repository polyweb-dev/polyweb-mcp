import { requestJson } from "@/shared/api/client"
import type {
  PublishedChannel,
  StartUpdateResponse,
  SystemUpdatePlanResponse,
  UpdateJobRecord,
} from "../model/types"

/** Fetch the resolved host upgrade plan (system_admin only). */
export async function fetchUpdatePlan(
  channel?: PublishedChannel
): Promise<SystemUpdatePlanResponse> {
  const path = channel
    ? `/api/v1/system/updates/plan?channel=${encodeURIComponent(channel)}`
    : "/api/v1/system/updates/plan"
  return requestJson<SystemUpdatePlanResponse>(path)
}

/** Request the host updater to begin an ordered upgrade (system_admin only). */
export async function startSystemUpdate(
  targetVersion: string,
  channel?: PublishedChannel,
  idempotencyKey?: string
): Promise<StartUpdateResponse> {
  return requestJson<StartUpdateResponse>("/api/v1/system/updates", {
    method: "POST",
    body: JSON.stringify({
      target_version: targetVersion,
      ...(channel ? { channel } : {}),
      ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
    }),
  })
}

/**
 * Poll protected update progress directly from the host updater (`/_updater/*`).
 *
 * Uses the job-scoped `progress_token` instead of an API JWT so progress
 * remains live and authenticated while `api` and `ui` restart during cutover.
 */
export async function fetchUpdaterProgress(
  progressUrl: string,
  progressToken: string
): Promise<UpdateJobRecord> {
  const separator = progressUrl.includes("?") ? "&" : "?"
  const response = await fetch(`${progressUrl}${separator}format=json`, {
    headers: {
      Authorization: `Bearer ${progressToken}`,
      Accept: "application/json",
    },
    cache: "no-store",
  })
  if (!response.ok) {
    throw new Error(`Progress check failed (HTTP ${response.status})`)
  }
  return (await response.json()) as UpdateJobRecord
}
