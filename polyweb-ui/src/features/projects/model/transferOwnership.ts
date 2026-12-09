import type { ProjectMember } from "@/domains/projects"
import { ApiError } from "@/shared/api/http"
import { memberSortLabel } from "./memberIdentity"

/** Active project admins eligible to receive provider ownership, sorted by display label. */
export function eligibleTransferTargets(
  members: readonly ProjectMember[],
  ownerId: string
): ProjectMember[] {
  return members
    .filter(
      (member) =>
        member.user_id !== ownerId &&
        member.account_active &&
        member.status === "active" &&
        member.role === "admin"
    )
    .sort((a, b) => memberSortLabel(a).localeCompare(memberSortLabel(b)))
}

/** Initial recipient id for the transfer dialog select. */
export function initialTransferTarget(
  admins: readonly ProjectMember[],
  initialUserId?: string
): string {
  return initialUserId ?? admins[0]?.user_id ?? ""
}

/** User-facing error message when loading project pools for transfer preview fails. */
export function poolLoadErrorMessage(failure: unknown): string {
  return failure instanceof ApiError && failure.status === 404
    ? "This action is not available yet"
    : "The pools did not load. Try again"
}

/** User-facing error message when transferring provider ownership fails. */
export function transferErrorMessage(failure: unknown): string {
  if (failure instanceof ApiError && failure.status === 404) {
    return "This action is not available yet"
  }
  if (failure instanceof ApiError && failure.status === 409) {
    return "The provider owner changed. Reload and try again"
  }
  return "The new provider owner must be an active project admin"
}
