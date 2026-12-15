import { Settings } from "lucide-react"
import { Link } from "react-router"
import { TAB_PATHS } from "../routes"
import { NAV_ICON_CLASS, navLinkClass } from "./navLinkClass"
import { attentionLabel } from "./useKeysNeedingAttention"

interface SidebarSettingsLinkProps {
  collapsed: boolean
  /** Provider keys needing attention, read once by the sidebar. */
  attention: number
  onNavigate?: () => void
}

/** Entry to the Settings area at the foot of the project sidebar. */
export function SidebarSettingsLink({ collapsed, attention, onNavigate }: SidebarSettingsLinkProps) {
  // The Settings entry repeats the Provider keys mark, so it shows from every project page.
  return (
    <div className="shrink-0 px-2">
      <Link
        to={TAB_PATHS.account}
        aria-label={attentionLabel("Settings", attention)}
        title={collapsed ? "Settings" : undefined}
        onClick={onNavigate}
        className={navLinkClass(collapsed, false)}
      >
        <Settings aria-hidden="true" className={NAV_ICON_CLASS} strokeWidth={1.75} />
        {!collapsed && <span className="truncate">Settings</span>}
        {attention > 0 && <span aria-hidden="true" title={attentionLabel("Provider keys", attention)} className={collapsed ? "absolute top-1 right-1 size-1.5 rounded-full bg-[var(--status-warning)]" : "ml-auto size-1.5 shrink-0 rounded-full bg-[var(--status-warning)]"} />}
      </Link>
    </div>
  )
}
