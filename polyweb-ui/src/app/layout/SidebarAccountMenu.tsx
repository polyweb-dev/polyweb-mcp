import { useState } from "react"
import { Popover as PopoverPrimitive } from "@base-ui/react/popover"
import { BookOpen, LogOut, Settings } from "lucide-react"
import { Link } from "react-router"
import { cn } from "cn"
import { accountDisplayName, authErrorText, useAuth } from "@/domains/auth"
import { getEmbeddedBuildInfo, resolveHelpUrl } from "@/domains/release"
import { identityInitial } from "@/shared/lib/identity"
import { MENU_ITEM_CLASS, MENU_SEPARATOR_CLASS } from "@/shared/ui/menuStyles"
import { TAB_PATHS } from "../routes"
import { AppearanceSwitcher } from "./AppearanceSwitcher"

const SIGN_OUT_FAILURE = "Sign out failed. Try again."

type AccountIdentity = {
  username: string | null
  first_name: string | null
  last_name: string | null
  email: string
}

/** One letter of the text avatar: the display name's, else the username's, else the email's. */
function avatarLetter(account: AccountIdentity): string {
  const username = account.username?.trim() ?? ""
  return identityInitial(accountDisplayName(account) ?? (username === "" ? null : username), account.email)
}

/**
 * Visible identity of the account: the full name with the username below it,
 * the name or username alone, and the email only when the account has neither
 * (the user's own account, so an empty row would be useless).
 */
function accountIdentityText(account: AccountIdentity): { primary: string; secondary: string | null } {
  const name = accountDisplayName(account)
  if (name === null) return { primary: account.email, secondary: null }
  const username = account.username?.trim() ?? ""
  return { primary: name, secondary: username !== "" && username !== name ? username : null }
}

/** Hover title: name and username only; the email shows only when it is the whole identity. */
function accountTitle(account: AccountIdentity): string {
  const { primary, secondary } = accountIdentityText(account)
  return secondary === null ? primary : `${primary} (${secondary})`
}

/**
 * Identity lines of the account row and popup: the full name above the
 * username, the single name or username, else the email alone.
 */
function identityLines(account: AccountIdentity) {
  const { primary, secondary } = accountIdentityText(account)
  return (
    <span className="flex min-w-0 flex-col text-left">
      <span
        className="truncate text-[13px] font-medium text-[var(--text-strong)]"
        title={secondary === null ? undefined : accountTitle(account)}
      >
        {primary}
      </span>
      {secondary !== null && (
        <span className="truncate text-[11px] text-[var(--muted)]">{secondary}</span>
      )}
    </span>
  )
}

/**
 * Sign out action of the account popup with its pending and error states.
 *
 * The action stays disabled while the logout promise waits. The error line
 * shows safe text only.
 */
function renderSignOutAction(
  pending: boolean,
  error: string | null,
  onSignOut: () => void
) {
  return (
    <>
      <button
        type="button"
        onClick={() => void onSignOut()}
        disabled={pending}
        className={MENU_ITEM_CLASS}
      >
        <LogOut aria-hidden="true" className="text-[var(--muted)]" strokeWidth={1.75} />
        <span>Sign out</span>
      </button>

      {error !== null && (
        <p role="alert" className="px-2 pb-2 pt-1 text-[12px] text-[var(--status-danger)]">
          {error}
        </p>
      )}
    </>
  )
}

interface SidebarAccountMenuProps {
  collapsed: boolean
}

/**
 * Account row of the sidebar foot and its account popover.
 *
 * One inset divider sits above the whole expanded account row. The row shows
 * the full name with the username below it (never the email, unless the
  * account has neither); no role text appears. The popup holds Appearance,
  * Settings and Sign out; it repeats the identity only for the collapsed avatar row. The
 * component reads the
 * safe account projection and the logout action from the auth barrel; it holds
 * no credential, and it renders nothing without a confirmed account.
 */
export function SidebarAccountMenu({ collapsed }: SidebarAccountMenuProps) {
  const { account, logout } = useAuth()
  const [open, setOpen] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)

  if (account === null) return null

  /** One accepted Sign out action on the current logout seam. */
  async function handleSignOut(): Promise<void> {
    if (pending) return
    setPending(true)
    setError(null)
    try {
      await logout()
      setOpen(false)
    } catch (reason) {
      setError(authErrorText(reason, SIGN_OUT_FAILURE))
    } finally {
      setPending(false)
    }
  }

  return (
    <PopoverPrimitive.Root open={open} onOpenChange={setOpen} modal={false}>
      {/* The divider sits before the entire avatar-and-text row and outside the
          trigger, so the row stays one button, both ends keep a visible gap,
          and the collapsed avatar-only row holds no rule. */}
      {!collapsed && (
        <div aria-hidden="true" className="mx-2 mb-2 h-px bg-[var(--border-subtle)]" />
      )}

      <PopoverPrimitive.Trigger
        type="button"
        aria-label="Open user menu"
        title={collapsed ? accountTitle(account) : undefined}
        className={cn(
          "flex h-10 w-full items-center rounded-md text-[13px] font-medium text-[var(--muted)] transition-colors hover:bg-[var(--raised)] hover:text-[var(--text-strong)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)] aria-expanded:bg-[var(--raised)] motion-reduce:transition-none",
          collapsed ? "justify-center px-0" : "gap-2.5 px-2"
        )}
      >
        <span
          aria-hidden="true"
          className="grid size-7 shrink-0 place-items-center rounded-full border border-[var(--border-subtle)] bg-[var(--raised)] text-[11px] font-semibold leading-none text-[var(--text-strong)]"
        >
          {avatarLetter(account)}
        </span>
        {!collapsed && identityLines(account)}
      </PopoverPrimitive.Trigger>

      <PopoverPrimitive.Portal>
        <PopoverPrimitive.Positioner
          side="top"
          align="start"
          sideOffset={8}
          className="z-60 outline-none"
        >
          <PopoverPrimitive.Popup
            // The first Escape closes this popup only: the drawer keeps its
            // own document listener and must not consume the same key press.
            onKeyDown={(event) => {
              if (open && event.key === "Escape") event.stopPropagation()
            }}
            className="w-56 max-w-[calc(100vw-1rem)] rounded-lg border border-[var(--border-subtle)] bg-[var(--elevated)] p-1.5 text-[var(--text)] shadow-lg outline-none"
          >
            <PopoverPrimitive.Title className="sr-only">User account</PopoverPrimitive.Title>

            {collapsed && (
              <>
                <div className="flex items-center gap-3 px-2 py-2">
                  <span
                    aria-hidden="true"
                    className="grid size-10 shrink-0 place-items-center rounded-full border border-[var(--border-subtle)] bg-[var(--secondary)] text-[13px] font-semibold leading-none text-[var(--text-strong)]"
                  >
                    {avatarLetter(account)}
                  </span>
                  {identityLines(account)}
                </div>
                <div className={MENU_SEPARATOR_CLASS} />
              </>
            )}

            <AppearanceSwitcher />
            <div className={MENU_SEPARATOR_CLASS} />
            <Link to={TAB_PATHS.account} className={MENU_ITEM_CLASS} onClick={() => setOpen(false)}>
              <Settings aria-hidden="true" className="text-[var(--muted)]" strokeWidth={1.75} />
              <span>Settings</span>
            </Link>
            <a
              href={resolveHelpUrl(getEmbeddedBuildInfo())}
              target="_blank"
              rel="noreferrer"
              className={MENU_ITEM_CLASS}
              onClick={() => setOpen(false)}
            >
              <BookOpen aria-hidden="true" className="text-[var(--muted)]" strokeWidth={1.75} />
              <span>Help</span>
              <span className="ml-auto font-mono text-[11px] text-[var(--muted)]">
                v{getEmbeddedBuildInfo().version}
              </span>
            </a>
            {renderSignOutAction(pending, error, handleSignOut)}
          </PopoverPrimitive.Popup>
        </PopoverPrimitive.Positioner>
      </PopoverPrimitive.Portal>
    </PopoverPrimitive.Root>
  )
}
