/** Plain-language title and next step for a stable trace error code. */
export interface TraceErrorCopy {
  title: string
  hint: string | null
}

const TRY_AGAIN = "Try again in a moment."
const PROVIDER_FAILED: TraceErrorCopy = { title: "The provider returned an error", hint: TRY_AGAIN }
const UNREACHABLE: TraceErrorCopy = { title: "Could not reach the provider", hint: TRY_AGAIN }
const NO_PROVIDER: TraceErrorCopy = {
  title: "No provider is set up for this project",
  hint: "Turn on a provider for this project on the Providers page.",
}
const POLYWEB_BUSY: TraceErrorCopy = { title: "Polyweb was briefly unavailable", hint: TRY_AGAIN }
const NOT_ALLOWED: TraceErrorCopy = { title: "Not allowed for this project", hint: null }
const FAILED: TraceErrorCopy = { title: "The request failed", hint: null }

const COPY: Readonly<Record<string, TraceErrorCopy>> = {
  budget_exhausted: {
    title: "Spending limit reached",
    hint: "The key hit its spending limit, so the provider was not called. Raise the limit or wait for it to reset.",
  },
  spend_exhausted: {
    title: "Spending limit reached",
    hint: "Raise the limit or wait for it to reset.",
  },
  budget_price_unknown: {
    title: "Price unknown under a spending limit",
    hint: "This key has a spending limit and the cost of this request is unknown, so it was not sent.",
  },
  quota_exhausted: {
    title: "Out of provider credits",
    hint: "The provider says this key has no credits left. Top up with the provider.",
  },
  payment_required: {
    title: "Out of provider credits",
    hint: "The provider asked for payment. Top up with the provider.",
  },
  rate_limited: { title: "Too many requests", hint: "The provider asked Polyweb to slow down. " + TRY_AGAIN },
  all_providers_failed: { title: "Every provider failed", hint: "Each provider that could serve this request returned an error." },
  http_error: PROVIDER_FAILED,
  provider_error: PROVIDER_FAILED,
  upstream_error: PROVIDER_FAILED,
  upstream_unavailable: PROVIDER_FAILED,
  bad_request: { title: "The provider rejected the request options", hint: "Check the options sent with the request." },
  timeout_error: { title: "The provider took too long to answer", hint: TRY_AGAIN },
  circuit_open: {
    title: "Provider paused after repeated failures",
    hint: "Polyweb skips it for a short time, then tries it again.",
  },
  unauthorized: { title: "The provider rejected the key", hint: "Check the key on the Provider keys page." },
  credential_changed: { title: "The provider key changed during the request", hint: TRY_AGAIN },
  bot_blocked: { title: "The website blocked automated access", hint: null },
  fetch_failed: { title: "Could not fetch the page", hint: null },
  invalid_response: { title: "The provider sent a response Polyweb could not read", hint: TRY_AGAIN },
  network_error: UNREACHABLE,
  transport_error: UNREACHABLE,
  provider_not_configured: NO_PROVIDER,
  no_eligible_provider: NO_PROVIDER,
  queue_saturated: { title: "Polyweb was too busy", hint: TRY_AGAIN },
  queue_expired: { title: "Timed out waiting to run", hint: TRY_AGAIN },
  authority_unavailable: POLYWEB_BUSY,
  execution_unavailable: POLYWEB_BUSY,
  service_unavailable: POLYWEB_BUSY,
  authentication_required: { title: "Sign-in required", hint: null },
  unauthenticated: { title: "Sign-in required", hint: null },
  not_permitted: NOT_ALLOWED,
  forbidden: NOT_ALLOWED,
  policy_denied: {
    title: "Blocked by project cost policy",
    hint: "Review project limits in Project Settings → ScrapeCreators.",
  },
  multi_credit_disabled: {
    title: "Multi-credit operations are disabled",
    hint: "Enable multi-credit ScrapeCreators operations in Project Settings → ScrapeCreators.",
  },
  paid_transcript_disabled: {
    title: "Paid AI transcription is disabled",
    hint: "Enable paid AI transcription in Project Settings → ScrapeCreators.",
  },
  upstream_cache_disabled: {
    title: "Upstream freshness cache reads are disabled",
    hint: "Enable ScrapeCreators upstream cache reads in Project Settings → ScrapeCreators.",
  },
  max_credits_per_call_exceeded: {
    title: "Request exceeds per-call credit cap",
    hint: "Raise the per-call credit cap in Project Settings → ScrapeCreators or pick a lower-cost route.",
  },
  url_multiplier_bypass_denied: {
    title: "URL cost-multiplier parameter blocked",
    hint: "Select paid options explicitly instead of passing multiplier parameters inside the URL.",
  },
  unbounded_paid_transcript: {
    title: "Long AI transcription is blocked",
    hint: "Unbounded per-minute transcription cannot be dispatched without an enforceable cap.",
  },
  team_pool_mapping_required: {
    title: "Team pool mapping required",
    hint: "Map this project to a ScrapeCreators team pool key on Provider keys.",
  },
  route_suspended: {
    title: "Route temporarily suspended",
    hint: "Try another route or provider while the upstream schema change is reviewed.",
  },
  api_key_credit_limit_exceeded: {
    title: "Project API key credit limit reached",
    hint: "Raise the key's credit limit or wait for the quota window to reset.",
  },
  not_found: { title: "Result not found", hint: null },
  request_rejected: { title: "The request was rejected", hint: "Polyweb could not accept this request as sent." },
  execution_failed: FAILED,
  server_error: FAILED,
}

/** Copy for a known stable code, or null so the caller can fall back. */
export function traceErrorCopy(code: string): TraceErrorCopy | null {
  return Object.hasOwn(COPY, code) ? COPY[code]! : null
}
