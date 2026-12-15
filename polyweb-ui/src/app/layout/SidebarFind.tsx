import { Search } from "lucide-react"
import { cn } from "cn"
import { commandShortcutLabel, openCommandPalette } from "./commandPaletteEvents"

interface SidebarFindProps {
  collapsed: boolean
  onNavigate?: () => void
}

/**
 * Find control under the project switcher. It opens the command palette,
 * which jumps to any project, section, settings page or common action.
 */
export function SidebarFind({ collapsed, onNavigate }: SidebarFindProps) {
  return (
    <div className="shrink-0 px-2 pb-3">
      <button
        type="button"
        aria-label="Find"
        aria-keyshortcuts="Meta+K Control+K"
        title={collapsed ? `Find (${commandShortcutLabel()})` : undefined}
        onClick={() => {
          onNavigate?.()
          openCommandPalette()
        }}
        className={cn(
          "flex h-8 w-full items-center rounded-md text-[13px] text-[var(--muted)] transition-colors hover:bg-[var(--raised)]/60 hover:text-[var(--text-strong)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]",
          collapsed ? "justify-center" : "gap-2.5 px-2.5"
        )}
      >
        <Search aria-hidden="true" className="size-4 shrink-0" strokeWidth={1.75} />
        {!collapsed && (
          <>
            <span className="flex-1 text-left">Find…</span>
            <kbd className="rounded border border-[var(--border-subtle)] px-1.5 font-sans text-[11px] text-[var(--muted)]">
              {commandShortcutLabel()}
            </kbd>
          </>
        )}
      </button>
    </div>
  )
}
