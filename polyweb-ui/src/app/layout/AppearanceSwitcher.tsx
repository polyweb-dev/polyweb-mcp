import { useId, useRef, useState, type KeyboardEvent } from "react"
import { Monitor, Moon, Sun } from "lucide-react"
import { cn } from "cn"
import { readThemePreference, setThemePreference, type ThemePreference } from "@/shared/lib/theme"

const OPTIONS: { value: ThemePreference; label: string; icon: typeof Sun }[] = [
  { value: "system", label: "System", icon: Monitor },
  { value: "dark", label: "Dark", icon: Moon },
  { value: "light", label: "Light", icon: Sun },
]
const ARROW_DELTA: Record<string, number> = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }

/**
 * Appearance row of the account menu: System, Dark or Light, saved on this
 * device. A radio group: Tab reaches the chosen option, arrows move the choice.
 */
export function AppearanceSwitcher() {
  const labelId = useId()
  const [preference, setPreference] = useState<ThemePreference>(readThemePreference)
  const buttons = useRef<Array<HTMLButtonElement | null>>([])
  const choose = (value: ThemePreference) => {
    setThemePreference(value)
    setPreference(value)
  }
  const onKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const delta = ARROW_DELTA[event.key]
    if (!delta) return
    event.preventDefault()
    const nextIndex = (index + delta + OPTIONS.length) % OPTIONS.length
    const next = OPTIONS[nextIndex]
    if (!next) return
    choose(next.value)
    buttons.current[nextIndex]?.focus()
  }
  return (
    <div className="flex items-center justify-between gap-2 px-2 py-1.5 text-[13px]">
      <span id={labelId} className="text-[var(--muted)]">Appearance</span>
      <div role="radiogroup" aria-labelledby={labelId} className="flex gap-0.5 rounded-md bg-[var(--surface)] p-0.5">
        {OPTIONS.map(({ value, label, icon: Icon }, index) => (
          <button
            key={value}
            ref={(element) => { buttons.current[index] = element }}
            type="button"
            role="radio"
            aria-checked={preference === value}
            tabIndex={preference === value ? 0 : -1}
            aria-label={label}
            title={label}
            onClick={() => choose(value)}
            onKeyDown={(event) => onKeyDown(event, index)}
            className={cn(
              "grid size-6 place-items-center rounded text-[var(--muted)] hover:text-[var(--text-strong)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--signal)]/50",
              preference === value && "bg-[var(--raised)] text-[var(--text-strong)]"
            )}
          >
            <Icon aria-hidden="true" className="size-3.5" />
          </button>
        ))}
      </div>
    </div>
  )
}
