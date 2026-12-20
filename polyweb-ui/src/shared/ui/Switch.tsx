import React, { useId } from "react"
import { Switch as SwitchPrimitive } from "@base-ui/react/switch"
import { cn } from "cn"

export interface SwitchProps {
  id?: string
  checked: boolean
  onChange: (checked: boolean) => void
  disabled?: boolean
  label?: string
  description?: string
  ariaLabel?: string
}

/** The visible label and description, tied to the switch by `htmlFor`. */
function switchLabel({ switchId, label, description, disabled }: {
  switchId: string
  label?: string
  description?: string
  disabled: boolean
}) {
  if (!label && !description) return null
  return (
    <label
      htmlFor={switchId}
      className={cn("flex flex-col", disabled ? "opacity-45" : "cursor-pointer")}
    >
      {label && (
        <span className="text-[13px] font-medium text-[var(--text-strong)] group-hover:text-[var(--text-strong)] transition-colors">
          {label}
        </span>
      )}
      {description && (
        <span className="text-[13px] text-[var(--muted)] leading-snug">{description}</span>
      )}
    </label>
  )
}

export const Switch: React.FC<SwitchProps> = ({
  id,
  checked,
  onChange,
  disabled = false,
  label,
  description,
  ariaLabel,
}) => {
  const generatedId = useId()
  const switchId = id || generatedId

  return (
    <div className="inline-flex items-center gap-3 select-none group has-[:disabled]:cursor-not-allowed">
      <SwitchPrimitive.Root
        id={switchId}
        checked={checked}
        disabled={disabled}
        onCheckedChange={(next) => onChange(next)}
        aria-label={ariaLabel ?? label}
        nativeButton
        render={<button type="button" />}
        className={cn(
          "relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border p-0.5 transition-colors duration-150 ease-out outline-none motion-reduce:transition-none",
          "before:absolute before:-inset-2 before:content-['']",
          "focus-visible:border-[var(--signal)] focus-visible:ring-2 focus-visible:ring-[var(--signal)]/40",
          checked
            ? "border-transparent bg-[var(--control-on)] disabled:opacity-70"
            : "border-[var(--control-off-border)] bg-[var(--control-off)] disabled:opacity-45",
          "disabled:cursor-not-allowed"
        )}
      >
        <SwitchPrimitive.Thumb
          aria-hidden="true"
          className={cn(
            "pointer-events-none block h-4 w-4 rounded-full shadow-sm transition-transform duration-200 ease-in-out motion-reduce:transition-none",
            checked
              ? "translate-x-[14px] bg-[var(--control-thumb)]"
              : "border border-[var(--control-off-border)] bg-[var(--control-off-thumb)]"
          )}
        />
      </SwitchPrimitive.Root>
      {switchLabel({ switchId, label, description, disabled })}
    </div>
  )
}
