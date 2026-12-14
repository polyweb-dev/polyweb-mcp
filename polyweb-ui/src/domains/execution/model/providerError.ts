import { ApiError, cacheOnlyMissMessage, errorMessage } from "@/shared/api/http";

interface StructuredProviderError {
  provider?: unknown;
  code?: unknown;
  status_code?: unknown;
}

const OPAQUE_PROVIDER_DETAIL =
  /^(?:(?:http\s+)?[45]\d{2}(?:\b.*)?|bad request|bad gateway|gateway time[- ]?out|service unavailable|internal server error|upstream(?: provider)? error|provider error|unknown api error|request timed out|timed out|circuit(?: breaker)?(?: is)? open|circuit_open|timeout_error|http_error|bad_request)$/i;

function isOpaqueDetail(detail: string): boolean {
  return detail === "" || OPAQUE_PROVIDER_DETAIL.test(detail);
}

function providerNameOf(
  raw: unknown,
  catalogNameOf?: (id: string) => string | undefined,
): string | null {
  if (!raw || typeof raw !== "object") return null;
  const { provider } = raw as StructuredProviderError;
  if (typeof provider !== "string") return null;
  const trimmed = provider.trim();
  if (!trimmed) return null;
  return (catalogNameOf?.(trimmed) ?? trimmed).trim();
}

function errorCodeOf(raw: unknown): string {
  if (!raw || typeof raw !== "object") return "";
  const { code } = raw as StructuredProviderError;
  return typeof code === "string" ? code.trim().toLowerCase() : "";
}

const OPAQUE_STATUS_TEMPLATES: Readonly<Record<number, (provider: string) => string>> = {
  422: (provider) =>
    `${provider} rejected the request (HTTP 422). Check your query or options.`,
  502: (provider) =>
    `${provider} returned an upstream error (HTTP 502). Try again or choose another provider.`,
  503: (provider) =>
    `${provider} is temporarily unavailable (HTTP 503). Try again or choose another provider.`,
  504: (provider) =>
    `${provider} timed out (HTTP 504). Try again or choose another provider.`,
};

const CODE_STATUS_OVERRIDES: Readonly<Record<string, number>> = {
  circuit_open: 503,
  timeout_error: 504,
};

function formatProviderStatusMessage(
  status: number,
  provider: string,
  code: string,
  opaque: boolean,
): string | null {
  const template = OPAQUE_STATUS_TEMPLATES[status];
  if (!template) return null;
  return opaque || CODE_STATUS_OVERRIDES[code] === status ? template(provider) : null;
}

/**
 * Format an execution error for Playground inline alerts and toasts.
 *
 * Replaces opaque upstream 502/503/504 (and opaque 422) provider errors with
 * actionable copy that names the provider, while keeping descriptive backend
 * messages (402 credits, 422 validation reasons, 429 rate limits, and
 * specific fetch or policy errors) intact.
 */
export function formatExecutionError(
  error: unknown,
  fallback: string,
  catalogNameOf?: (id: string) => string | undefined,
): string {
  if (!(error instanceof ApiError)) return errorMessage(error, fallback);
  const cacheMiss = cacheOnlyMissMessage(error);
  if (cacheMiss !== null) return cacheMiss;

  const provider = providerNameOf(error.raw, catalogNameOf);
  if (provider === null) return errorMessage(error, fallback);

  const formatted = formatProviderStatusMessage(
    error.status,
    provider,
    errorCodeOf(error.raw),
    isOpaqueDetail(error.detail.trim()),
  );
  return formatted ?? errorMessage(error, fallback);
}
