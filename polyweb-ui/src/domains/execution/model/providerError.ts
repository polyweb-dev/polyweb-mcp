import { ApiError, cacheOnlyMissMessage, errorMessage } from "@/shared/api/http";

interface StructuredProviderError {
  provider?: unknown;
  code?: unknown;
  status_code?: unknown;
  detail?: unknown;
}

const OPAQUE_PROVIDER_DETAIL =
  /^(?:(?:http\s+)?[45]\d{2}(?:\b.*)?|bad request|bad gateway|gateway time[- ]?out|service unavailable|internal server error|upstream(?: provider)? error|provider error|unknown api error|request timed out|timed out|circuit(?: breaker)?(?: is)? open|circuit_open|timeout_error|http_error|bad_request)$/i;

const SECRET_OR_DIAGNOSTIC_PATTERNS: readonly RegExp[] = [
  /\bsc_(?:live_|mock|test_)?[A-Za-z0-9_-]{8,}\b/g,
  /\bBearer\s+[A-Za-z0-9._~+/=-]{8,}/gi,
  /(?:x-api-key|api[_-]?key|authorization)\s*[:=]\s*\S+/gi,
  /(?:credits?_?remaining|credit_?count|remaining_?credits?)\s*[:=]\s*\d+/gi,
];

/** Scrub accidental secrets or balance fragments before rendering any error string. */
export function sanitizeExecutionError(message: string): string {
  let cleaned = message;
  for (const pattern of SECRET_OR_DIAGNOSTIC_PATTERNS) {
    cleaned = cleaned.replace(pattern, "[redacted]");
  }
  return cleaned;
}

function isOpaqueDetail(detail: string): boolean {
  return detail === "" || OPAQUE_PROVIDER_DETAIL.test(detail);
}

function structuredNode(raw: unknown): StructuredProviderError | null {
  if (!raw || typeof raw !== "object") return null;
  const candidate = raw as StructuredProviderError;
  if (candidate.provider !== undefined || candidate.code !== undefined) return candidate;
  if (candidate.detail && typeof candidate.detail === "object" && !Array.isArray(candidate.detail)) {
    return candidate.detail as StructuredProviderError;
  }
  return candidate;
}

function providerNameOf(
  raw: unknown,
  catalogNameOf?: (id: string) => string | undefined,
): string | null {
  const node = structuredNode(raw);
  if (node === null || typeof node.provider !== "string") return null;
  const trimmed = node.provider.trim();
  if (!trimmed) return null;
  return (catalogNameOf?.(trimmed) ?? trimmed).trim();
}

function errorCodeOf(raw: unknown): string {
  const node = structuredNode(raw);
  if (node === null || typeof node.code !== "string") return "";
  return node.code.trim().toLowerCase();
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

const SAFE_POLICY_TEMPLATES: Readonly<Record<string, (provider: string) => string>> = {
  multi_credit_disabled: (provider) =>
    `${provider} multi-credit operations are disabled for this project. Enable them in Project Settings → Execution.`,
  paid_transcript_disabled: (provider) =>
    `${provider} paid AI transcription is disabled for this project. Enable it in Project Settings → Execution.`,
  upstream_cache_disabled: (provider) =>
    `${provider} upstream freshness cache reads are disabled for this project. Enable them in Project Settings → Execution.`,
  unbounded_paid_transcript: (provider) =>
    `${provider} long AI transcription has no enforceable credit ceiling and is blocked.`,
  team_pool_mapping_required: (provider) =>
    `${provider} requires a team pool credential mapping for this project. Configure a pool key in Provider keys.`,
  route_suspended: (provider) =>
    `This ${provider} route is temporarily suspended after an upstream contract change. Try another route or provider.`,
  budget_price_unknown: (provider) =>
    `${provider} price is unknown under an active spending limit, so the call was blocked before dispatch.`,
  api_key_credit_limit_exceeded: (provider) =>
    `The project API key reached its ${provider} credit limit for this window.`,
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
  const policyTemplate = SAFE_POLICY_TEMPLATES[code];
  if (policyTemplate) return policyTemplate(provider);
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
 * specific fetch or policy errors) intact and secret-safe.
 */
export function formatExecutionError(
  error: unknown,
  fallback: string,
  catalogNameOf?: (id: string) => string | undefined,
): string {
  if (!(error instanceof ApiError)) return sanitizeExecutionError(errorMessage(error, fallback));
  const cacheMiss = cacheOnlyMissMessage(error);
  if (cacheMiss !== null) return cacheMiss;

  const provider = providerNameOf(error.raw, catalogNameOf);
  if (provider === null) return sanitizeExecutionError(errorMessage(error, fallback));

  const formatted = formatProviderStatusMessage(
    error.status,
    provider,
    errorCodeOf(error.raw),
    isOpaqueDetail(error.detail.trim()),
  );
  return sanitizeExecutionError(formatted ?? errorMessage(error, fallback));
}
