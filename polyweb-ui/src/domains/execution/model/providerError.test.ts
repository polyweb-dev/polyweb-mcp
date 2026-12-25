import { describe, expect, it } from "vitest";
import { catalogNameOf } from "@/domains/providers";
import { ApiError } from "@/shared/api/http";
import { formatExecutionError } from "./providerError";

describe("formatExecutionError", () => {
  it.each([
    {
      name: "503 opaque HTTP 503",
      error: new ApiError(503, "HTTP 503", {
        detail: "HTTP 503",
        provider: "firecrawl",
        code: "http_error",
        status_code: 503,
      }),
      expected: "Firecrawl is temporarily unavailable (HTTP 503). Try again or choose another provider.",
    },
    {
      name: "503 circuit_open",
      error: new ApiError(503, "circuit breaker open for exa", {
        detail: "circuit breaker open for exa",
        provider: "exa",
        code: "circuit_open",
        status_code: null,
      }),
      expected: "Exa is temporarily unavailable (HTTP 503). Try again or choose another provider.",
    },
    {
      name: "504 timeout_error",
      error: new ApiError(504, "request timed out", {
        detail: "request timed out",
        provider: "brave",
        code: "timeout_error",
        status_code: null,
      }),
      expected: "Brave Search timed out (HTTP 504). Try again or choose another provider.",
    },
    {
      name: "504 opaque HTTP 504",
      error: new ApiError(504, "HTTP 504", {
        detail: "HTTP 504",
        provider: "you",
        code: "http_error",
        status_code: 504,
      }),
      expected: "You.com timed out (HTTP 504). Try again or choose another provider.",
    },
    {
      name: "502 opaque HTTP 500/502",
      error: new ApiError(502, "HTTP 500", {
        detail: "HTTP 500",
        provider: "tavily",
        code: "http_error",
        status_code: 500,
      }),
      expected: "Tavily returned an upstream error (HTTP 502). Try again or choose another provider.",
    },
    {
      name: "422 opaque HTTP 422",
      error: new ApiError(422, "HTTP 422", {
        detail: "HTTP 422",
        provider: "brave",
        code: "http_error",
        status_code: 422,
      }),
      expected: "Brave Search rejected the request (HTTP 422). Check your query or options.",
    },
    {
      name: "unknown provider falls back to raw provider id",
      error: new ApiError(503, "HTTP 503", {
        detail: "HTTP 503",
        provider: "acme-search",
        code: "http_error",
        status_code: 503,
      }),
      expected:
        "acme-search is temporarily unavailable (HTTP 503). Try again or choose another provider.",
    },
  ])("formats $name with a readable provider-named message", ({ error, expected }) => {
    expect(formatExecutionError(error, "Search failed", catalogNameOf)).toBe(expected);
  });

  it.each([
    {
      name: "402 credits exhausted",
      error: new ApiError(402, "Firecrawl is out of credits. Wait until reset or upgrade.", {
        detail: "Firecrawl is out of credits. Wait until reset or upgrade.",
        provider: "firecrawl",
      }),
      expected: "Firecrawl is out of credits. Wait until reset or upgrade.",
    },
    {
      name: "422 descriptive caller validation",
      error: new ApiError(422, "offset is only supported by Brave Web Search", {
        detail: "offset is only supported by Brave Web Search",
        provider: "brave",
        code: "bad_request",
        status_code: null,
      }),
      expected: "offset is only supported by Brave Web Search",
    },
    {
      name: "502 descriptive fetch rejection",
      error: new ApiError(502, "target site blocked automated access: HTTP 403", {
        detail: "target site blocked automated access: HTTP 403",
        provider: "firecrawl",
        code: "bot_blocked",
        status_code: 403,
      }),
      expected: "target site blocked automated access: HTTP 403",
    },
    {
      name: "503 without provider (setup notice)",
      error: new ApiError(503, "no provider is configured", {
        detail: "no provider is configured",
      }),
      expected: "no provider is configured",
    },
    {
      name: "504 cache_only_miss",
      error: new ApiError(504, "No cached result", {
        code: "cache_only_miss",
        bypass_reason: "cache_miss",
      }),
      expected: "Not in cache. Switch cache mode to Auto or Live to fetch upstream",
    },
  ])("preserves descriptive $name messages", ({ error, expected }) => {
    expect(formatExecutionError(error, "Search failed", catalogNameOf)).toBe(expected);
  });

  it("formats ScrapeCreators policy errors safely and scrubs inline secrets or balance tokens", () => {
    const livePolicyDenied = new ApiError(
      403,
      "ScrapeCreators multi-credit route 'google.search.company_ads' (25 credits) requires multi-credit execution to be enabled by a project admin",
      {
        code: "policy_denied",
        provider: "scrapecreators",
        retryable: false,
        retry_after_s: null,
        billed: false,
        request_id: "trace-123",
        detail: {
          provider: "scrapecreators",
          code: "policy_denied",
          message:
            "ScrapeCreators multi-credit route 'google.search.company_ads' (25 credits) requires multi-credit execution to be enabled by a project admin",
          retryable: false,
          status_code: 403,
          details: { origin: "local", reasons: ["multi_credit_disabled"], route_id: "google.search.company_ads" },
        },
      },
    );
    const multiText = formatExecutionError(livePolicyDenied, "Search failed", catalogNameOf);
    expect(multiText).toContain("ScrapeCreators multi-credit operations are disabled");
    expect(multiText).toContain("Project Settings → ScrapeCreators");
    expect(multiText).not.toContain("google.search.company_ads");

    const capDenied = new ApiError(403, "cap exceeded", {
      detail: {
        provider: "scrapecreators",
        code: "policy_denied",
        details: { reasons: ["max_credits_per_call_exceeded"] },
      },
    });
    expect(formatExecutionError(capDenied, "Search failed", catalogNameOf)).toContain(
      "per-call credit cap",
    );

    const leaky = new ApiError(
      400,
      "upstream rejected key sc_live_secret_token_99887766 creditCount=987654",
      { detail: "upstream rejected key sc_live_secret_token_99887766 creditCount=987654" },
    );
    const formatted = formatExecutionError(leaky, "Search failed", catalogNameOf);
    expect(formatted).not.toContain("sc_live_secret_token_99887766");
    expect(formatted).not.toContain("987654");
    expect(formatted).toContain("[redacted]");
  });
});
