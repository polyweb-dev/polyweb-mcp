/** Longest server message shown inline before it is cut with an ellipsis. */
const MAX_MESSAGE_CHARS = 240

/** One readable line from a server message: whitespace collapsed, empty text or a raw JSON dump replaced by `fallback`, long text cut short. */
export function readableMessage(raw: string | null | undefined, fallback: string, max = MAX_MESSAGE_CHARS): string {
  const text = raw?.replace(/\s+/g, " ").trim() ?? ""
  if (!text || text.startsWith("{") || /^\[\s*[{"]/.test(text)) return fallback
  return text.length > max ? `${text.slice(0, max - 1).trimEnd()}…` : text
}
