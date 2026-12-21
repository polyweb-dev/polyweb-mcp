import type { LucideIcon } from "lucide-react"
import { NavLink } from "react-router"
import { ArrowUpCircle, BrainCircuit, ChartPie, Database, HardDrive, KeyRound, Library, UserRound } from "lucide-react"
import { useProjectsOptional } from "@/domains/projects"
import { TAB_PATHS, canAccessRoute, type TabId } from "../routes"
import { NAV_ICON_CLASS, navLinkClass } from "./navLinkClass"
import { attentionLabel } from "./useKeysNeedingAttention"

interface NavItem {
  id: TabId
  label: string
  icon: LucideIcon
}

interface NavGroup {
  label: string
  items: NavItem[]
}

/**
 * Settings area groups: what belongs to the signed-in person first, then
 * the installation-wide administration pages.
 */
const GROUPS: NavGroup[] = [
  {
    label: "Personal",
    items: [
      { id: "account", label: "Account", icon: UserRound },
      { id: "accountKeys", label: "Provider keys", icon: KeyRound },
    ],
  },
  {
    label: "Administration",
    items: [
      { id: "settings", label: "Provider catalog", icon: Library },
      { id: "quotas", label: "Quotas", icon: ChartPie },
      { id: "models", label: "Models", icon: BrainCircuit },
      { id: "storage", label: "Storage", icon: HardDrive },
      { id: "cache", label: "Cache", icon: Database },
      { id: "updates", label: "Updates", icon: ArrowUpCircle },
    ],
  },
]

interface NavListProps {
  collapsed: boolean
  /** Provider keys needing attention, read once by the sidebar. */
  attention: number
  onNavigate?: () => void
}

/**
 * Navigation of the Settings area.
 *
 * The list filters with the same permission helper as the route gate, reading
 * the live system access descriptor, so a caller never sees a link to a page
 * it cannot open. A gated link stays hidden until the descriptor has loaded,
 * and a group with no visible link drops its heading.
 */
export function NavList({ collapsed, attention: keysAttention, onNavigate }: NavListProps) {
  const { systemAccess } = useProjectsOptional()

  const row = ({ id, label, icon: Icon }: NavItem) => {
    // Only Provider keys carries the mark: some key there needs attention.
    const attention = id === "accountKeys" ? keysAttention : 0
    return (
      <NavLink
        key={id}
        to={TAB_PATHS[id]}
        end
        aria-label={attentionLabel(label, attention)}
        title={collapsed ? label : undefined}
        onClick={onNavigate}
        className={({ isActive }) => navLinkClass(collapsed, isActive)}
      >
        <Icon aria-hidden="true" className={NAV_ICON_CLASS} strokeWidth={1.75} />
        {!collapsed && <span className="truncate">{label}</span>}
        {attention > 0 && <span aria-hidden="true" title={attentionLabel("Provider keys", attention)} className={collapsed ? "absolute top-1 right-1 size-1.5 rounded-full bg-[var(--status-warning)]" : "ml-auto size-1.5 shrink-0 rounded-full bg-[var(--status-warning)]"} />}
      </NavLink>
    )
  }

  return (
    <nav aria-label="Settings" className="flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto px-2 pb-3">
      {GROUPS.map((group) => {
        const visible = group.items.filter((item) => canAccessRoute(item.id, systemAccess))
        if (visible.length === 0) return null
        return (
          <div key={group.label} className="flex flex-col gap-0.5">
            {collapsed ? (
              <hr aria-hidden="true" className="mx-2 my-2 border-[var(--border-subtle)]" />
            ) : (
              <p className="px-2.5 pt-4 pb-1.5 text-[12px] text-[var(--muted)]">{group.label}</p>
            )}
            {visible.map(row)}
          </div>
        )
      })}
    </nav>
  )
}
