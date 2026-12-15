import type { StepState } from "./useSetupProgress"

export interface SetupStep {
  id: "provider" | "playground" | "agent"
  text: string
  to: string
  done: boolean
}

const DISMISS_PREFIX = "polyweb:setup-guide-hidden:"

/** Dismissal is per account and project, so one person closing it never hides it for another. */
function dismissKey(accountId: string, projectId: string): string {
  return `${DISMISS_PREFIX}${accountId}:${projectId}`
}

export function readDismissed(accountId: string, projectId: string): boolean {
  try {
    return window.localStorage.getItem(dismissKey(accountId, projectId)) === "1"
  } catch {
    return false
  }
}

export function writeDismissed(accountId: string, projectId: string) {
  try {
    window.localStorage.setItem(dismissKey(accountId, projectId), "1")
  } catch {
    // Storage can be blocked; hiding then lasts for this page view only.
  }
}

/** The three getting-started steps; a step the caller cannot read is left out. */
export function setupSteps(projectId: string, progress: {
  hasEffective: boolean
  triedSearch: StepState
  agentConnected: StepState
}): SetupStep[] {
  const steps: (Omit<SetupStep, "done"> & { done: StepState })[] = [
    { id: "provider", text: "Turn on a search provider", to: `/p/${projectId}/providers`, done: progress.hasEffective },
    { id: "playground", text: "Try a search in the Playground", to: `/p/${projectId}/playground`, done: progress.triedSearch },
    { id: "agent", text: "Connect your agent with an API key", to: `/p/${projectId}/api-keys`, done: progress.agentConnected },
  ]
  return steps.filter((step): step is SetupStep => step.done !== null)
}
