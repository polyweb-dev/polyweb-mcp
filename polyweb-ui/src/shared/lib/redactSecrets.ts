/** Client-side scrubbing of typed secrets from any message shown back to the operator. */

const REDACTED = "[redacted]"
const REGEX_META_RE = /[.*+?^${}()|[\]\\]/g
const PCT_HEX_RE = /%[0-9a-f]{2}/gi

const hexAtom = (c: string): string => (/[a-f]/i.test(c) ? `[${c.toUpperCase()}${c.toLowerCase()}]` : c)
const formToPattern = (form: string): string =>
  form
    .replace(REGEX_META_RE, "\\$&")
    .replace(PCT_HEX_RE, (hex) => `%${hexAtom(hex[1] ?? "")}${hexAtom(hex[2] ?? "")}`)

/** Replace every literal and URL-encoded occurrence (case-insensitive %XX, longest-first) of each non-empty secret. */
export function redactSecrets(text: string, secrets: readonly string[]): string {
  const forms = new Set<string>()
  for (const raw of secrets) {
    const secret = raw.trim()
    if (!secret) continue
    const encoded = encodeURIComponent(secret)
    forms.add(secret)
    forms.add(encoded)
    forms.add(encoded.replace(/%2F/gi, "/"))
  }
  if (forms.size === 0) return text
  const ordered = [...forms].sort((a, b) => b.length - a.length)
  return text.replace(new RegExp(ordered.map(formToPattern).join("|"), "g"), REDACTED)
}
