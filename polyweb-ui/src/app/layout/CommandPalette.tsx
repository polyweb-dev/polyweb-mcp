import { useEffect, useState } from "react"
import type { KeyboardEvent } from "react"
import { Dialog as DialogPrimitive } from "@base-ui/react/dialog"
import { CornerDownLeft, Search } from "lucide-react"
import { useNavigate } from "react-router"
import { cn } from "cn"
import { Dialog, DialogOverlay, DialogPortal } from "@/shared/ui/dialog"
import { filterCommands, type CommandItem } from "./commandItems"
import { useCommandItems } from "./useCommandItems"
import { OPEN_COMMAND_PALETTE_EVENT } from "./commandPaletteEvents"

/** Open the palette on ⌘K / Ctrl+K and on the shared open event. */
function usePaletteOpenState() {
  const [open, setOpen] = useState(false)
  useEffect(() => {
    const onKeyDown = (event: globalThis.KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault()
        setOpen((previous) => !previous)
      }
    }
    const onOpen = () => setOpen(true)
    window.addEventListener("keydown", onKeyDown)
    window.addEventListener(OPEN_COMMAND_PALETTE_EVENT, onOpen)
    return () => {
      window.removeEventListener("keydown", onKeyDown)
      window.removeEventListener(OPEN_COMMAND_PALETTE_EVENT, onOpen)
    }
  }, [])
  return [open, setOpen] as const
}

function moveActive(event: KeyboardEvent<HTMLInputElement>, count: number, setActive: (update: (value: number) => number) => void) {
  if (count === 0) return
  const step = event.key === "ArrowDown" ? 1 : -1
  event.preventDefault()
  setActive((value) => (value + step + count) % count)
}

/**
 * Command palette (⌘K): one search box that jumps to any project, any
 * section of the open project, any Settings page, or a common action such as
 * New project or Add provider key. Every entry comes from the same permission
 * helpers as the navigation, so it never offers a page the caller cannot open.
 */
export function CommandPalette() {
  const [open, setOpen] = usePaletteOpenState()
  const [query, setQuery] = useState("")
  const [active, setActive] = useState(0)
  const navigate = useNavigate()
  const items = useCommandItems()
  const results = filterCommands(items, query)

  const close = (next: boolean) => {
    setOpen(next)
    if (!next) {
      setQuery("")
      setActive(0)
    }
  }
  const run = (item: CommandItem | undefined) => {
    if (item === undefined) return
    close(false)
    navigate(item.path)
  }
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") moveActive(event, results.length, setActive)
    if (event.key === "Enter") {
      event.preventDefault()
      run(results[active])
    }
  }

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogPortal>
        <DialogOverlay className="bg-black/50" />
        <DialogPrimitive.Popup
          aria-label="Find"
          className="fixed top-[12vh] left-1/2 z-50 flex max-h-[70vh] w-[min(640px,calc(100%-2rem))] -translate-x-1/2 flex-col overflow-hidden rounded-xl border border-[var(--border-subtle)] bg-[var(--elevated)] text-[var(--text)] shadow-2xl outline-none"
        >
          <div className="flex items-center gap-2.5 border-b border-[var(--border-subtle)] px-4">
            <Search aria-hidden="true" className="size-4 shrink-0 text-[var(--muted)]" />
            <input
              autoFocus
              role="combobox"
              aria-expanded="true"
              aria-controls="command-palette-results"
              aria-activedescendant={results[active] ? `command-${results[active].id}` : undefined}
              aria-label="Search projects, pages and actions"
              placeholder="Search projects, pages and actions…"
              value={query}
              onChange={(event) => {
                setQuery(event.target.value)
                setActive(0)
              }}
              onKeyDown={onKeyDown}
              className="h-12 flex-1 bg-transparent text-[14px] text-[var(--text-strong)] outline-none placeholder:text-[var(--muted)]"
            />
          </div>
          <div id="command-palette-results" role="listbox" aria-label="Results" className="min-h-0 flex-1 overflow-y-auto p-1.5">
            {results.length === 0 && <p className="px-3 py-6 text-center text-[13px] text-[var(--muted)]">No matches</p>}
            {results.map((item, index) => (
              <div key={item.id}>
                {(index === 0 || results[index - 1]?.group !== item.group) && (
                  <p className="px-2.5 pt-2.5 pb-1 text-[11px] font-medium tracking-wide text-[var(--muted)] uppercase">{item.group}</p>
                )}
                <div
                  id={`command-${item.id}`}
                  role="option"
                  aria-selected={index === active}
                  onMouseMove={() => setActive(index)}
                  onClick={() => run(item)}
                  className={cn(
                    "flex h-9 cursor-pointer items-center gap-2 rounded-md px-2.5 text-[13px]",
                    index === active ? "bg-[var(--raised)] text-[var(--text-strong)]" : "text-[var(--text)]"
                  )}
                >
                  <span className="min-w-0 flex-1 truncate">{item.label}</span>
                  {index === active && <CornerDownLeft aria-hidden="true" className="size-3.5 text-[var(--muted)]" />}
                </div>
              </div>
            ))}
          </div>
        </DialogPrimitive.Popup>
      </DialogPortal>
    </Dialog>
  )
}
