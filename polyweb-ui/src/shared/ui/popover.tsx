import type { KeyboardEvent } from "react"
import { Popover as PopoverPrimitive } from "@base-ui/react/popover"
import { cn } from "cn"

/**
 * Popover shell of the current theme.
 *
 * The primitive supplies the trigger wiring, the Escape key, the outside press,
 * and the focus return. The trigger carries `aria-haspopup`, `aria-expanded`,
 * and `aria-controls`. Only the shown surface comes from this file.
 *
 * The caller mounts the content only while the popover is open, so a closed
 * popover leaves no element behind and the focus returns to the trigger.
 */

function Popover({ ...props }: PopoverPrimitive.Root.Props) {
  return <PopoverPrimitive.Root data-slot="popover" {...props} />
}

function PopoverTrigger({ ...props }: PopoverPrimitive.Trigger.Props) {
  return <PopoverPrimitive.Trigger data-slot="popover-trigger" {...props} />
}

function PopoverTitle({ ...props }: PopoverPrimitive.Title.Props) {
  return <PopoverPrimitive.Title data-slot="popover-title" {...props} />
}

function PopoverContent({
  className,
  side = "bottom",
  align = "end",
  sideOffset = 6,
  alignOffset = 0,
  children,
  ...props
}: PopoverPrimitive.Popup.Props &
  Pick<
    PopoverPrimitive.Positioner.Props,
    "align" | "alignOffset" | "side" | "sideOffset"
  >) {
  return (
    <PopoverPrimitive.Portal>
      <PopoverPrimitive.Positioner
        align={align}
        alignOffset={alignOffset}
        side={side}
        sideOffset={sideOffset}
        collisionPadding={8}
        className="isolate z-50"
      >
        <PopoverPrimitive.Popup
          data-slot="popover-content"
          className={cn(
            "z-50 w-80 origin-(--transform-origin) rounded-lg p-4 text-xs/relaxed shadow-xl outline-none data-open:animate-in data-open:fade-in-0 data-open:zoom-in-95",
            className
          )}
          style={{
            background: "var(--elevated)",
            border: "1px solid var(--border-subtle)",
            color: "var(--text)",
          }}
          {...props}
        >
          {children}
        </PopoverPrimitive.Popup>
      </PopoverPrimitive.Positioner>
    </PopoverPrimitive.Portal>
  )
}

function enabledMenuButtons(container: HTMLElement | null): HTMLButtonElement[] {
  return container ? Array.from(container.querySelectorAll<HTMLButtonElement>("button:not(:disabled)")) : []
}

/** Focus the first enabled action button inside an open menu popover. */
function focusFirstPopoverAction(container: HTMLElement | null): void {
  enabledMenuButtons(container)[0]?.focus()
}

function nextPopoverActionIndex(key: string, current: number, count: number): number | null {
  if (key === "Home") return 0
  if (key === "End") return count - 1
  if (key === "ArrowDown") return current === -1 ? 0 : (current + 1) % count
  if (key === "ArrowUp") return current === -1 ? count - 1 : (current - 1 + count) % count
  return null
}

/** Predictable Arrow/Home/End keyboard focus traversal inside action popovers. */
function handlePopoverActionKeyDown(event: KeyboardEvent<HTMLElement>, container: HTMLElement | null): void {
  const buttons = enabledMenuButtons(container)
  if (buttons.length === 0) return
  const next = nextPopoverActionIndex(event.key, buttons.indexOf(document.activeElement as HTMLButtonElement), buttons.length)
  if (next === null) return
  event.preventDefault()
  buttons[next]?.focus()
}

export { Popover, PopoverTrigger, PopoverTitle, PopoverContent, focusFirstPopoverAction, handlePopoverActionKeyDown }
