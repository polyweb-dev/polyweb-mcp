import type { RenderAddCapacity } from "@/features/providers"
import { AddCapacityDialog } from "@/features/vault"

/**
 * The workspace composition for Project Providers tests: adding capacity
 * opens the Keys and pools flow for the one project, as `app/ProjectWorkspace`
 * wires it.
 */
export const renderAddCapacity: RenderAddCapacity = ({ project, ...request }) => (
  <AddCapacityDialog {...request} project={project} projects={[project]} />
)
