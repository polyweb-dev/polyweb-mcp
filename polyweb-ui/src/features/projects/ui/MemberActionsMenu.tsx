import { useEffect, useRef } from "react"
import type { ReactNode } from "react"
import { MoreHorizontal } from "lucide-react"
import type { ProjectMember } from "@/domains/projects"
import {
  MENU_ITEM_CLASS,
  MENU_ITEM_DANGER_CLASS,
  MENU_SEPARATOR_CLASS,
  MENU_TRIGGER_ICON_CLASS,
} from "@/shared/ui/menuStyles"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
  focusFirstPopoverAction,
  handlePopoverActionKeyDown,
} from "@/shared/ui/popover"
import type { ProjectMembersController } from "../model/useProjectMembersController"
import { memberActionLabel, memberDetailLabel } from "../model/memberIdentity"
import { MemberRoleItems } from "./MemberRoleItems"

/** One destructive member action waiting for its confirmation. */
export interface PendingMemberAction {
  title: string
  body: string
  confirm: string
  run: () => void
}

const LAST_ADMIN_REASON = "A project needs one active admin."

function menuButton(key: string, label: string, onClick: () => void, danger = false): ReactNode {
  return (
    <button key={key} type="button" className={danger ? MENU_ITEM_DANGER_CLASS : MENU_ITEM_CLASS} onClick={onClick}>
      {label}
    </button>
  )
}

export interface MemberActionsMenuProps {
  member: ProjectMember
  projectName: string
  canManage: boolean
  canAssign: boolean
  /** The caller's own row offers no Suspend. */
  isSelf: boolean
  /** The member is the project's only active admin: the admin role stays. */
  lastAdmin: boolean
  controller: ProjectMembersController
  open: boolean
  onOpenChange: (open: boolean) => void
  /** Route one destructive item through the confirmation dialog. */
  onConfirm: (action: PendingMemberAction) => void
  ownerId?: string | null
  callerIsProviderOwner?: boolean
  onPermissions?: (member: ProjectMember) => void
  onTransfer?: (member: ProjectMember) => void
}

function statusReason(isOwner: boolean, lastAdmin: boolean, admin: boolean, ownerId: string | null | undefined): string | undefined {
  if (isOwner) return "Transfer provider ownership first."
  if (lastAdmin) return LAST_ADMIN_REASON
  if (admin && ownerId === undefined) return "Provider ownership is not available yet."
  return undefined
}

function ownershipLabel(props: { allowed: boolean; isOwner: boolean; isSelf: boolean; admin: boolean; active: boolean }): string | undefined {
  if (!props.allowed) return undefined
  if (props.isOwner) return "Transfer provider ownership"
  if (!props.isSelf && props.admin && props.active) return "Make provider owner"
  return undefined
}

interface MemberMenuState {
  admin: boolean
  /** Why Suspend and Remove are disabled, if they are. */
  reason: string | undefined
  ownershipAction: string | undefined
}

function memberMenuState(
  member: ProjectMember,
  props: Pick<MemberActionsMenuProps, "isSelf" | "lastAdmin" | "ownerId"> & { canTransfer: boolean }
): MemberMenuState {
  const admin = member.role === "admin"
  const isOwner = props.ownerId != null && member.user_id === props.ownerId
  return {
    admin,
    reason: statusReason(isOwner, props.lastAdmin, admin, props.ownerId),
    ownershipAction: ownershipLabel({ allowed: props.canTransfer, isOwner, isSelf: props.isSelf, admin,
      active: member.account_active && member.status === "active" }),
  }
}

/** Action menu for one project member. */
export function MemberActionsMenu({
  member,
  projectName,
  canManage,
  canAssign,
  isSelf,
  lastAdmin,
  controller,
  open,
  onOpenChange,
  onConfirm,
  ownerId,
  callerIsProviderOwner = false,
  onPermissions,
  onTransfer,
}: MemberActionsMenuProps) {
  const directly = (run: () => Promise<void>) => () => {
    onOpenChange(false)
    void run()
  }

  /** Close the menu before handing the member to an optional row callback. */
  const closeThen = (handler: ((member: ProjectMember) => void) | undefined) =>
    handler && (() => { onOpenChange(false); handler(member) })

  const { admin, reason, ownershipAction } = memberMenuState(member, {
    isSelf, lastAdmin, ownerId, canTransfer: callerIsProviderOwner && onTransfer !== undefined,
  })

  const suspend = () =>
    onConfirm({
      title: `Suspend ${memberActionLabel(member)}`,
      body: `${memberDetailLabel(member)} loses access to ${projectName} until reactivated`,
      confirm: "Suspend",
      run: () => void controller.setStatus(member, "suspended"),
    })

  const removeMember = () =>
    onConfirm({
      title: `Remove ${memberActionLabel(member)}`,
      body: `${memberDetailLabel(member)} loses all access to ${projectName}`,
      confirm: "Remove from project",
      run: () => void controller.remove(member),
    })

  const contentRef = useRef<HTMLDivElement>(null)
  const menuLabel = `Actions for ${memberActionLabel(member)}`

  useEffect(() => {
    if (!open) return
    const frame = window.requestAnimationFrame(() => focusFirstPopoverAction(contentRef.current))
    return () => window.cancelAnimationFrame(frame)
  }, [open])

  return (
    <Popover open={open} onOpenChange={onOpenChange}>
      <PopoverTrigger
        aria-label={menuLabel}
        disabled={controller.pending}
        className={MENU_TRIGGER_ICON_CLASS}
      >
        <MoreHorizontal aria-hidden="true" className="size-4" />
      </PopoverTrigger>
      <PopoverContent
        ref={contentRef}
        aria-label={menuLabel}
        align="end"
        sideOffset={4}
        className="w-60 p-1"
        onKeyDown={(event) => handlePopoverActionKeyDown(event, contentRef.current)}
      >
        {canAssign && (
          <MemberRoleItems member={member} admin={admin} isSelf={isSelf} reason={reason} ownershipAction={ownershipAction}
            onPermissions={closeThen(onPermissions)}
            onTransfer={closeThen(onTransfer)}
            onChangeRole={directly(() => controller.assign(member, admin ? "project_member" : "project_admin"))} />
        )}
        {canManage && (
          <>
            {canAssign && <div aria-hidden="true" className={MENU_SEPARATOR_CLASS} />}
            {member.status === "active"
              ? !isSelf && <button type="button" className={MENU_ITEM_DANGER_CLASS} disabled={Boolean(reason)} title={reason} onClick={suspend}>Suspend member</button>
              : menuButton("reactivate", "Reactivate member", directly(() => controller.setStatus(member, "active")))}
            <button type="button" className={MENU_ITEM_DANGER_CLASS} disabled={Boolean(reason)} title={reason} onClick={removeMember}>Remove from project</button>
          </>
        )}
      </PopoverContent>
    </Popover>
  )
}
