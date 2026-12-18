/** Client-side check for admin-entered model and cache endpoint URLs; the server re-validates every write. */

const HTTP_URL_RE = /^https?:\/\/[^/\s?#\\@]+(?::\d+)?(?:\/[^\s?#\\]*)?$/i
export const ENDPOINT_URL_ERROR = "Enter a valid http or https URL without query or spaces"

/** An empty value is valid (the server default applies); anything else must be a plain http(s) URL. */
export const isValidEndpointUrl = (raw: string | null): boolean => !raw?.trim() || HTTP_URL_RE.test(raw.trim())
