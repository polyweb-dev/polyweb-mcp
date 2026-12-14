import type { StepState } from "./useSetupProgress"

export interface SetupStep {
  text: string
  to: string
  done: StepState
}

const DISMISS_PREFIX = "polyweb:setup-guide-hidden:"

export function readDismissed(projectId: string): boolean {
  try {
    return window.localStorage.getItem(DISMISS_PREFIX + projectId) === "1"
  } catch {
    return false
  }
}

export function writeDismissed(projectId: string) {
  try {
    window.localStorage.setItem(DISMISS_PREFIX + projectId, "1")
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
  const steps: SetupStep[] = [
    { text: "Turn on a search provider", to: `/p/${projectId}/providers`, done: progress.hasEffective },
    { text: "Try a search in the Playground", to: `/p/${projectId}/playground`, done: progress.triedSearch },
    { text: "Connect your agent with an API key", to: `/p/${projectId}/api-keys`, done: progress.agentConnected },
  ]
  return steps.filter((step) => step.done !== null)
}
