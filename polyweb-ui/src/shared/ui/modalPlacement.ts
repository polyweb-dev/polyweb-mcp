import { createContext, useContext } from "react"

/**
 * Where a Modal opens. `center` is the classic dialog; `side` is a panel
 * docked to the right edge, used for configuring one object (a provider of a
 * project, a key) while the list it belongs to stays visible.
 */
export type ModalPlacement = "center" | "side"

/**
 * A page wraps a group of dialogs in this provider to open them as a side
 * panel without threading a prop through every step of a multi-step flow.
 * Confirmation dialogs reset it to `center`.
 */
export const ModalPlacementContext = createContext<ModalPlacement>("center")

export function useModalPlacement(): ModalPlacement {
  return useContext(ModalPlacementContext)
}
