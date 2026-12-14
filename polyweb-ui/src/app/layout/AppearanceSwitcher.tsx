import { useState } from "react"
import { Monitor, Moon, Sun } from "lucide-react"
import { cn } from "cn"
import { readThemePreference, setThemePreference, type ThemePreference } from "@/shared/lib/theme"

const OPTIONS: { value: ThemePreference; label: string; icon: typeof Sun }[] = [
  { value: "system", label: "System", icon: Monitor },
  { value: "dark", label: "Dark", icon: Moon },
  { value: "light", label: "Light", icon: Sun },
]

/** Appearance row of the account menu: System, Dark or Light, saved on this device. */
export function AppearanceSwitcher() {
  const [preference, setPreference] = useState<ThemePreference>(readThemePreference)
  return (
    <div className="flex items-center justify-between gap-2 px-2 py-1.5 text-[13px]">
      <span id="appearance-label" className="text-[var(--muted)]">Appearance</span>
      <div role="radiogroup" aria-labelledby="appearance-label" className="flex gap-0.5 rounded-md bg-[var(--surface)] p-0.5">
        {OPTIONS.map(({ value, label, icon: Icon }) => (
          <button
            key={value}
            type="button"
            role="radio"
            aria-checked={preference === value}
            aria-label={label}
            title={label}
            onClick={() => {
              setThemePreference(value)
              setPreference(value)
            }}
            className={cn(
              "grid size-6 place-items-center rounded text-[var(--muted)] hover:text-[var(--text-strong)]",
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
