import { useEffect, useRef, useState } from "react"
import { cn } from "cn"
import type { StringPresetOption } from "@/domains/settings"
import { Select } from "@/shared/ui/select"
import type { SelectOption } from "@/shared/ui/select"
import { TextField } from "@/shared/ui/TextField"

const CUSTOM_OPTION = "__custom__"

interface StringBounds {
  minLength: number
  maxLength: number
}

interface StringSettingControlProps {
  id: string
  label: string
  value: string
  bounds: StringBounds
  presets?: readonly StringPresetOption[]
  placeholder?: string
  mono?: boolean
  disabled: boolean
  onChange: (value: string) => void
  /** Called on mount, on every validity change, and with `true` on unmount. */
  onValidity?: (valid: boolean) => void
}

function hasControlChars(text: string): boolean {
  for (let index = 0; index < text.length; index += 1) {
    const code = text.charCodeAt(index)
    if (code < 0x20 || (code >= 0x7f && code <= 0x9f) || code === 0x2028 || code === 0x2029) {
      return true
    }
  }
  return false
}

function validateString(
  text: string,
  bounds: StringBounds
): { value: string; error: null } | { value: null; error: string } {
  if (hasControlChars(text)) return { value: null, error: "Control characters are not allowed" }
  const trimmed = text.trim()
  if (trimmed.length < bounds.minLength) return { value: null, error: "Enter a value" }
  if (trimmed.length > bounds.maxLength) {
    return { value: null, error: `Use at most ${bounds.maxLength} characters` }
  }
  return { value: trimmed, error: null }
}

function presetOptionsOf(presets: readonly StringPresetOption[]): SelectOption[] {
  return [
    ...presets.map((preset) => ({
      value: preset.value,
      label: preset.label,
      ...(preset.description !== undefined ? { description: preset.description } : {}),
    })),
    { value: CUSTOM_OPTION, label: "Custom model ID…", description: "Any OpenRouter SystemOne ID" },
  ]
}

function isPreset(presets: readonly StringPresetOption[], value: string): boolean {
  return presets.some((preset) => preset.value === value)
}

/**
 * String input of one settings field, optionally backed by curated presets
 * plus a "Custom model ID…" escape hatch for arbitrary OpenRouter model IDs.
 * Only validated values reach the draft; invalid input is reported so Save
 * refuses to write it.
 */
export function StringSettingControl(props: StringSettingControlProps) {
  const { id, label, value, bounds, presets, placeholder, mono = false, disabled, onChange, onValidity } = props
  const hasPresets = presets !== undefined && presets.length > 0
  const [text, setText] = useState(value)
  const [customMode, setCustomMode] = useState(() => !hasPresets || !isPreset(presets, value))
  const validation = validateString(text, bounds)
  const invalid = validation.error !== null
  const report = useRef(onValidity)

  useEffect(() => {
    report.current = onValidity
  })
  useEffect(() => {
    report.current?.(!invalid)
  }, [invalid])
  useEffect(() => () => report.current?.(true), [])

  function handleTextChange(nextText: string): void {
    setText(nextText)
    const checked = validateString(nextText, bounds)
    if (checked.value !== null) onChange(checked.value)
  }

  function handlePresetChange(next: string): void {
    if (next === CUSTOM_OPTION) {
      setCustomMode(true)
      return
    }
    setCustomMode(false)
    setText(next)
    onChange(next)
  }

  const options = hasPresets ? presetOptionsOf(presets) : []
  const selectedPreset = customMode ? CUSTOM_OPTION : text

  return (
    <div className="space-y-2">
      {hasPresets && (
        <Select
          id={id}
          ariaLabel={label}
          align="end"
          value={selectedPreset}
          options={options}
          disabled={disabled}
          onValueChange={handlePresetChange}
          renderValue={(selected) => {
            if (selected === CUSTOM_OPTION) return <span className="truncate">Custom model ID</span>
            const match = presets.find((option) => option.value === selected)
            return <span className="truncate">{match?.label ?? selected}</span>
          }}
          renderOption={(option) => (
            <span className="flex min-w-0 items-center justify-between gap-3">
              <span className="truncate">{option.label}</span>
              {option.description !== undefined && (
                <span
                  className={cn(
                    "truncate text-[12px] text-[var(--muted)]",
                    option.value !== CUSTOM_OPTION && mono && "font-mono text-[11px]"
                  )}
                >
                  {option.description}
                </span>
              )}
            </span>
          )}
        />
      )}
      {customMode && (
        <div className="[&_label]:sr-only">
          <TextField
            id={hasPresets ? `${id}-custom` : id}
            label={hasPresets ? `Custom ${label}` : label}
            type="text"
            value={text}
            disabled={disabled}
            placeholder={placeholder}
            maxLength={bounds.maxLength}
            mono={mono}
            error={validation.error}
            onChange={handleTextChange}
          />
        </div>
      )}
    </div>
  )
}
