import { describe, expect, it } from "vitest"
import {
  TraceDecodeError,
  mapTraceDetail,
  mapTraceList,
  mapTracePage,
  mapTraceSummary,
} from "./mappers"
import { deriveProviderAttempts } from "./traceDerivations"
import { deriveTraceLatencySummary } from "./tracePresentation"
import {
  AGGREGATED_TRACE_ID,
  ERROR_TRACE_ID,
  SUCCESS_TRACE_ID,
  aggregatedTraceDetailFixture,
  errorTraceDetailFixture,
  errorTraceSummaryFixture,
  traceDetailFixture,
  traceListFixture,
  traceSummaryFixture,
} from "@/test/fixtures/activity"

/**
 * Wire -> domain decoding for the Activity trace read API. The list must stay
 * payload-free (no query/results rows leak through), unknown operations are
 * preserved as null rather than coerced to Search, malformed rows are dropped
 * from the list, and an unusable detail payload raises TraceDecodeError.
 */
describe("mapTraceSummary", () => {
  it("decodes a valid search summary row", () => {
    const summary = mapTraceSummary(traceSummaryFixture())

    expect(summary).toMatchObject({
      traceId: SUCCESS_TRACE_ID,
      operation: "search",
      startedAt: "2026-09-29T09:15:00.000000Z",
      durationMs: 248,
      provider: "keenable",
      providerLabel: "Keenable",
      outcome: "success",
      resultCount: 2,
      error: null,
    })
  })

  it("decodes a valid fetch error summary row", () => {
    const summary = mapTraceSummary(errorTraceSummaryFixture())

    expect(summary).toMatchObject({
      traceId: ERROR_TRACE_ID,
      operation: "fetch",
      outcome: "error",
      resultCount: null,
      error: { type: "http_error", message: "HTTP 502" },
    })
  })

  it("preserves unknown operations as null instead of coercing to Search", () => {
    for (const operation of ["answer", "ANSWER", "Search", "", 42, null]) {
      const summary = mapTraceSummary(traceSummaryFixture({ operation }))
      expect(summary?.operation).toBeNull()
    }
  })

  it("keeps search and fetch operations intact", () => {
    expect(mapTraceSummary(traceSummaryFixture({ operation: "search" }))?.operation).toBe(
      "search"
    )
    expect(
      mapTraceSummary(traceSummaryFixture({ operation: "fetch" }))?.operation
    ).toBe("fetch")
  })

  it("rejects non-canonical trace identifiers", () => {
    for (const trace_id of [
      "not-a-trace-id",
      "E1C2D3A4B5C6D7E8F9012345678ABCDE",
      "e1c2d3a4",
      "",
      null,
      123,
    ]) {
      expect(mapTraceSummary(traceSummaryFixture({ trace_id }))).toBeNull()
    }
  })

  it("rejects rows with unusable timing", () => {
    expect(mapTraceSummary(traceSummaryFixture({ started_at: "yesterday" }))).toBeNull()
    expect(mapTraceSummary(traceSummaryFixture({ started_at: null }))).toBeNull()
    expect(mapTraceSummary(traceSummaryFixture({ duration_ms: -5 }))).toBeNull()
    expect(mapTraceSummary(traceSummaryFixture({ duration_ms: Number.NaN }))).toBeNull()
    expect(mapTraceSummary(traceSummaryFixture({ duration_ms: "248" }))).toBeNull()
    expect(mapTraceSummary(traceSummaryFixture({ duration_ms: null }))).toBeNull()
  })

  it("rejects non-object payloads", () => {
    for (const payload of [null, undefined, [], "trace", 42]) {
      expect(mapTraceSummary(payload)).toBeNull()
    }
  })

  it("labels a missing provider with an em dash and aggregates explicitly", () => {
    expect(mapTraceSummary(traceSummaryFixture({ provider: null }))?.providerLabel).toBe(
      "—"
    )
    expect(mapTraceSummary(traceSummaryFixture({ provider: "" }))?.providerLabel).toBe(
      "—"
    )
    expect(
      mapTraceSummary(traceSummaryFixture({ provider: "aggregated" }))?.providerLabel
    ).toBe("All providers")
  })

  it("falls back to error for unknown outcomes", () => {
    expect(mapTraceSummary(traceSummaryFixture({ outcome: "bogus" }))?.outcome).toBe(
      "error"
    )
  })

  it("decodes billing, routing, request_id, and sanitized options on summary and detail", () => {
    const summary = mapTraceSummary(
      traceSummaryFixture({
        request_id: SUCCESS_TRACE_ID,
        billed: false,
        cost_usd: "0",
        routing: { mode: "require", providers: ["firecrawl"], fallback: false },
        provider_options: { firecrawl: { country: "US" } },
      })
    )
    expect(summary).toMatchObject({
      requestId: SUCCESS_TRACE_ID,
      billed: false,
      costUsd: "0",
      routing: { mode: "require", providers: ["firecrawl"], fallback: false },
      providerOptions: { firecrawl: { country: "US" } },
    })

    const detail = mapTraceDetail(
      errorTraceDetailFixture({
        provider: null,
        billed: true,
        cost_usd: "0.0050",
        request_options: { limit: 5, provider_options: { firecrawl: { safe: true } } },
        spans: [
          {
            span_id: "2200000000000000",
            parent_span_id: null,
            name: "polyweb.provider",
            stage: "Provider request",
            kind: "client",
            provider: "firecrawl",
            started_at: "2026-09-29T09:20:00.006000Z",
            ended_at: "2026-09-29T09:20:00.500000Z",
            duration_ms: 494,
            outcome: "error",
            error: { type: "quota_exhausted", message: "Firecrawl quota or credits exhausted (HTTP 402)" },
            events: [],
          },
        ],
      })
    )
    expect(detail.provider).toBe("firecrawl")
    expect(detail.providerLabel).toBe("Firecrawl")
    expect(detail.billed).toBe(true)
    expect(detail.costUsd).toBe("0.0050")
    expect(detail.requestOptions).toEqual({ limit: 5, provider_options: { firecrawl: { safe: true } } })
  })
})

describe("mapTraceList", () => {
  it("decodes the list payload with newest-first rows", () => {
    const summaries = mapTraceList(traceListFixture())

    expect(summaries).toHaveLength(3)
    expect(summaries[0]?.traceId).toBe(AGGREGATED_TRACE_ID)
    expect(summaries[1]?.traceId).toBe(SUCCESS_TRACE_ID)
    expect(summaries[2]?.traceId).toBe(ERROR_TRACE_ID)
  })

  it("labels the aggregated row as All providers", () => {
    const summaries = mapTraceList(traceListFixture())

    expect(summaries[0]?.provider).toBe("aggregated")
    expect(summaries[0]?.providerLabel).toBe("All providers")
  })

  it("drops malformed rows while keeping usable ones", () => {
    const summaries = mapTraceList({
      items: [
        traceSummaryFixture(),
        { trace_id: "junk", operation: "search" },
        null,
        "row",
        traceSummaryFixture({ trace_id: "zz".padEnd(32, "z"), duration_ms: -1 }),
        errorTraceSummaryFixture(),
      ],
      generated_at: "2026-09-29T09:25:00.000000Z",
    })

    expect(summaries.map((summary) => summary.traceId)).toEqual([
      SUCCESS_TRACE_ID,
      ERROR_TRACE_ID,
    ])
  })

  it("decodes an empty list to an empty array", () => {
    expect(mapTraceList({ items: [], generated_at: "x" })).toEqual([])
  })

  it("throws TraceDecodeError when the payload has no list", () => {
    for (const payload of [{}, { items: "nope" }, { items: null }, null, []]) {
      expect(() => mapTraceList(payload)).toThrow(TraceDecodeError)
    }
  })
})

describe("mapTracePage", () => {
  it("keeps the opaque next cursor beside the decoded rows", () => {
    const page = mapTracePage(traceListFixture({ next_cursor: "opaque" }))
    expect(page.items).toHaveLength(3)
    expect(page.nextCursor).toBe("opaque")
  })

  it("reads a missing, null, or empty cursor as the last page", () => {
    expect(mapTracePage(traceListFixture()).nextCursor).toBeNull()
    expect(mapTracePage(traceListFixture({ next_cursor: null })).nextCursor).toBeNull()
    expect(mapTracePage(traceListFixture({ next_cursor: "" })).nextCursor).toBeNull()
  })
})

describe("mapTraceDetail", () => {
  it("decodes search detail with input, results, and ordered stages", () => {
    const detail = mapTraceDetail(traceDetailFixture())

    expect(detail.traceId).toBe(SUCCESS_TRACE_ID)
    expect(detail.input).toBe("distributed consensus algorithms")
    expect(detail.output?.kind).toBe("search_results")
    if (detail.output?.kind === "search_results") {
      expect(detail.output.query).toBe("distributed consensus algorithms")
      expect(detail.output.results).toHaveLength(2)
      expect(detail.output.results[0]).toMatchObject({
        title: "Consensus algorithms explained",
        url: "https://docs.polyweb.dev/consensus",
        snippet: "Raft, Paxos, and where each applies.",
        source: "keenable",
        score: 0.94,
      })
    }
    expect(detail.stages.map((stage) => stage.name)).toEqual([
      "POST /search",
      "polyweb.backend",
      "polyweb.provider",
      "polyweb.provider.http",
      "polyweb.provider.parse",
      "polyweb.results",
      "polyweb.response",
    ])
    expect(detail.stages[0]?.durationMs).toBe(248)
    expect(detail.totalMs).toBe(248)
  })

  it("decodes fetch detail with the fetched URL as input", () => {
    const detail = mapTraceDetail(errorTraceDetailFixture())

    expect(detail.traceId).toBe(ERROR_TRACE_ID)
    expect(detail.operation).toBe("fetch")
    expect(detail.input).toBe("https://docs.polyweb.dev/getting-started")
    expect(detail.output).toBeNull()
    expect(detail.error).toMatchObject({ type: "http_error", message: "HTTP 502" })
    expect(detail.stages).toHaveLength(2)
    expect(detail.stages[1]?.error).toMatchObject({
      type: "http_error",
      message: "HTTP 502",
    })
    expect(detail.stages[1]?.events.map((event) => event.name)).toEqual(["exception"])
  })

  it("throws TraceDecodeError for an unusable detail payload", () => {
    expect(() => mapTraceDetail({})).toThrow(TraceDecodeError)
    expect(() => mapTraceDetail(null)).toThrow(TraceDecodeError)
    expect(() => mapTraceDetail(traceDetailFixture({ trace_id: "bad" }))).toThrow(
      TraceDecodeError
    )
    expect(() => mapTraceDetail(traceDetailFixture({ started_at: "never" }))).toThrow(
      TraceDecodeError
    )
    expect(() => mapTraceDetail(traceDetailFixture({ duration_ms: -1 }))).toThrow(
      TraceDecodeError
    )
  })

  it("decodes fetch_document output with content length", () => {
    const detail = mapTraceDetail(
      traceDetailFixture({
        operation: "fetch",
        input: "https://example.com/doc",
        output: {
          kind: "fetch_document",
          url: "https://example.com/doc",
          title: "Doc",
          content: "hello world",
          content_length: 11,
          truncated: false,
        },
      })
    )

    expect(detail.output).toMatchObject({
      kind: "fetch_document",
      url: "https://example.com/doc",
      contentLength: 11,
      truncated: false,
    })
  })

  it("maps unknown output shapes to null instead of fabricating results", () => {
    expect(
      mapTraceDetail(traceDetailFixture({ output: { kind: "answer_text" } })).output
    ).toBeNull()
    expect(mapTraceDetail(traceDetailFixture({ output: null })).output).toBeNull()
    expect(mapTraceDetail(traceDetailFixture({ output: "results" })).output).toBeNull()
  })

  it("drops results without a URL and defaults missing fields", () => {
    const detail = mapTraceDetail(
      traceDetailFixture({
        output: {
          kind: "search_results",
          query: "q",
          results: [
            { title: "No URL here" },
            {
              title: "Has URL",
              url: "https://example.com/a",
            },
          ],
        },
      })
    )

    if (detail.output?.kind !== "search_results") throw new Error("expected search output")
    expect(detail.output.results).toHaveLength(1)
    expect(detail.output.results[0]).toMatchObject({
      title: "Has URL",
      url: "https://example.com/a",
      snippet: "",
      source: null,
      score: null,
    })
  })

  it("drops stages with invalid span ids and measures offsets from the trace start", () => {
    const detail = mapTraceDetail(
      traceDetailFixture({
        spans: [
          {
            span_id: "bogus",
            parent_span_id: null,
            name: "POST /search",
            stage: "Search request",
            kind: "server",
            started_at: "2026-09-29T09:15:00.000000Z",
            duration_ms: 10,
            outcome: "success",
            error: null,
            events: [],
          },
          {
            span_id: "aabbccddeeff0011",
            parent_span_id: null,
            name: "POST /search",
            stage: "Search request",
            kind: "server",
            started_at: "2026-09-29T09:15:00.100000Z",
            duration_ms: 10,
            outcome: "success",
            error: null,
            events: [],
          },
        ],
      })
    )

    expect(detail.stages).toHaveLength(1)
    expect(detail.stages[0]?.offsetMs).toBe(100)
  })

  it("keeps parallel provider spans overlapping instead of sequential", () => {
    const detail = mapTraceDetail(
      traceDetailFixture({
        outcome: "partial",
        spans: [
          {
            span_id: "aabbccddeeff0011",
            parent_span_id: null,
            name: "POST /search",
            stage: "Search request",
            kind: "server",
            started_at: "2026-09-29T09:15:00.000000Z",
            duration_ms: 200,
            outcome: "partial",
            error: null,
            events: [],
          },
          {
            span_id: "aabbccddeeff0022",
            parent_span_id: "aabbccddeeff0011",
            name: "polyweb.provider",
            stage: "Provider request",
            kind: "client",
            started_at: "2026-09-29T09:15:00.010000Z",
            duration_ms: 150,
            outcome: "success",
            error: null,
            events: [],
          },
          {
            span_id: "aabbccddeeff0033",
            parent_span_id: "aabbccddeeff0011",
            name: "polyweb.provider",
            stage: "Provider request",
            kind: "client",
            started_at: "2026-09-29T09:15:00.012000Z",
            duration_ms: 150,
            outcome: "error",
            error: { type: "http_error", message: "HTTP 502" },
            events: [],
          },
        ],
      })
    )

    expect(detail.outcome).toBe("partial")
    expect(detail.stages[1]?.offsetMs).toBe(10)
    expect(detail.stages[2]?.offsetMs).toBe(12)
    expect(detail.stages[2]?.error).toMatchObject({ type: "http_error" })
  })

  it("keeps event attributes structured instead of stringifying them", () => {
    const detail = mapTraceDetail(aggregatedTraceDetailFixture())
    const providerStage = detail.stages.find(
      (stage) => stage.name === "polyweb.provider"
    )!

    expect(providerStage).toBeDefined()
    const response = providerStage.events.find(
      (event) => event.name === "polyweb.provider.response"
    )!
    expect(response).toBeDefined()
    expect(response.attributes.result_count).toBe(3)
    expect(response.attributes.results).toHaveLength(3)
    const first = (response.attributes.results as Record<string, unknown>[])[0]!
    expect(first).toMatchObject({ source: "keenable", score: 0.92 })
  })

  it("keeps raw event attributes in the mapper and decodes provider results when deriving attempts", () => {
    const rawResults = [
      { title: "No URL here" },
      "not an object",
      null,
      {
        url: "https://example.com/a",
        title: 42,
        snippet: { nested: true },
        source: "keenable",
        score: "0.5",
        injected: "<script>alert(1)</script>",
      },
      {
        title: "Valid",
        url: "https://example.com/b",
        snippet: "A snippet",
        source: "exa",
        score: 0.5,
      },
    ]
    const hostile = mapTraceDetail(
      aggregatedTraceDetailFixture({
        spans: (aggregatedTraceDetailFixture().spans as Record<string, unknown>[]).map(
          (span) =>
            span.name === "polyweb.provider"
              ? {
                  ...span,
                  events: [
                    {
                      name: "polyweb.provider.response",
                      timestamp: "2026-09-29T09:10:02.045000Z",
                      attributes: { result_count: 2, results: rawResults },
                    },
                  ],
                }
              : span
        ),
      })
    )

    // The mapper deliberately does not sanitize event attributes: they stay raw.
    const providerStage = hostile.stages.find(
      (stage) => stage.name === "polyweb.provider"
    )!
    const rawEvent = providerStage.events.find(
      (event) => event.name === "polyweb.provider.response"
    )!
    expect(rawEvent.attributes.results).toHaveLength(rawResults.length)

    // The shared decoder runs in the derivation and is what guarantees safety.
    const [attempt] = deriveProviderAttempts(hostile.stages, null)
    expect(attempt!.results).toEqual([
      {
        title: "https://example.com/a",
        url: "https://example.com/a",
        snippet: "",
        source: "keenable",
        score: null,
      },
      {
        title: "Valid",
        url: "https://example.com/b",
        snippet: "A snippet",
        source: "exa",
        score: 0.5,
      },
    ])
    expect(attempt!.results.every((result) => !("injected" in result))).toBe(true)
  })

  it("drops events with unusable name or timestamp while keeping valid ones", () => {
    const detail = mapTraceDetail(
      traceDetailFixture({
        spans: [
          {
            span_id: "aabbccddeeff0011",
            parent_span_id: null,
            name: "POST /search",
            stage: "Search request",
            kind: "server",
            started_at: "2026-09-29T09:15:00.000000Z",
            duration_ms: 10,
            outcome: "success",
            error: null,
            events: [
              { name: "good", timestamp: "2026-09-29T09:15:00.001000Z", attributes: { a: 1 } },
              { name: null, timestamp: "2026-09-29T09:15:00.001000Z", attributes: {} },
              { name: "bad-time", timestamp: "yesterday", attributes: {} },
              "not-an-event",
            ],
          },
        ],
      })
    )

    expect(detail.stages[0]?.events.map((event) => event.name)).toEqual(["good"])
    expect(detail.stages[0]?.events[0]?.attributes).toEqual({ a: 1 })
  })

  it("decodes non-record attributes objects to an empty record", () => {
    const detail = mapTraceDetail(
      traceDetailFixture({
        spans: [
          {
            span_id: "aabbccddeeff0011",
            parent_span_id: null,
            name: "POST /search",
            stage: "Search request",
            kind: "server",
            started_at: "2026-09-29T09:15:00.000000Z",
            duration_ms: 10,
            outcome: "success",
            error: null,
            events: [
              {
                name: "weird",
                timestamp: "2026-09-29T09:15:00.001000Z",
                attributes: "flattened",
              },
            ],
          },
        ],
      })
    )

    expect(detail.stages[0]?.events[0]?.attributes).toEqual({})
  })
})

describe("decodeSearchResults", () => {
  it("decodes shared result lists with original order preserved", async () => {
    const { decodeSearchResults } = await import("./mappers")
    const results = decodeSearchResults([
      { title: "B", url: "https://example.com/b", source: "tavily", score: 0.5 },
      { title: "A", url: "https://example.com/a", source: "keenable", score: 0.9 },
    ])

    expect(results.map((result) => result.url)).toEqual([
      "https://example.com/b",
      "https://example.com/a",
    ])
  })

  it("returns an empty list for non-array payloads", async () => {
    const { decodeSearchResults } = await import("./mappers")

    expect(decodeSearchResults(null)).toEqual([])
    expect(decodeSearchResults("results")).toEqual([])
    expect(decodeSearchResults({})).toEqual([])
  })

  it("coerces non-numeric scores to null instead of fabricating them", async () => {
    const { decodeSearchResults } = await import("./mappers")
    const [result] = decodeSearchResults([
      { title: "A", url: "https://example.com/a", score: "0.9" },
    ])

    expect(result?.score).toBeNull()
  })
})

/**
 * The wire `spans[*].provider` field is the source of truth for provider
 * identity (PLAN §6.3 item 2): `mapStages` decodes `record.provider` with
 * `asString` (malformed/non-string → null) into `TraceStage.providerId`.
 */
describe("mapTraceDetail span provider identity", () => {
  function stageById(detail: { stages: Array<Record<string, unknown>> }, spanId: string) {
    const stage = detail.stages.find((candidate) => candidate.spanId === spanId)
    if (stage === undefined) throw new Error(`missing stage ${spanId}`)
    return stage
  }

  it("decodes the span-level provider field to TraceStage.providerId", () => {
    const detail = mapTraceDetail(aggregatedTraceDetailFixture()) as unknown as {
      stages: Array<Record<string, unknown>>
    }

    expect(stageById(detail, "a100000000000003")).toMatchObject({ providerId: "keenable" })
    expect(stageById(detail, "a100000000000006")).toMatchObject({ providerId: "tavily" })
  })

  it("exposes all seven deterministic fanout identities in wire order", () => {
    const detail = mapTraceDetail(aggregatedTraceDetailFixture()) as unknown as {
      stages: Array<Record<string, unknown>>
    }
    const providerStages = detail.stages.filter(
      (stage) => stage.name === "polyweb.provider"
    )

    expect(providerStages).toHaveLength(7)
    expect(providerStages.map((stage) => stage.providerId)).toEqual([
      "keenable",
      "tavily",
      "brave",
      "exa",
      "firecrawl",
      "youcom",
      "parallel",
    ])
  })

  it("preserves provider on the failed/empty attempt that carries no results", () => {
    const detail = mapTraceDetail(aggregatedTraceDetailFixture()) as unknown as {
      stages: Array<Record<string, unknown>>
    }

    expect(stageById(detail, "f100000000000001")).toMatchObject({
      providerId: "parallel",
      outcome: "error",
    })
    expect(stageById(detail, "c100000000000001")).toMatchObject({ providerId: "exa" })
  })

  it("keeps providerId null when the span carries no provider (nullable legacy)", () => {
    const detail = mapTraceDetail(
      traceDetailFixture({
        spans: [
          {
            span_id: "aabbccddeeff0011",
            parent_span_id: null,
            name: "POST /search",
            stage: "Search request",
            kind: "server",
            started_at: "2026-09-29T09:15:00.000000Z",
            duration_ms: 10,
            outcome: "success",
            error: null,
            events: [],
          },
        ],
      })
    ) as unknown as { stages: Array<Record<string, unknown>> }

    expect(detail.stages[0]?.providerId).toBeNull()
  })

  it("rejects malformed provider values to null instead of leaking them", () => {
    for (const provider of [42, {}, [], true]) {
      const detail = mapTraceDetail(
        traceDetailFixture({
          spans: [
            {
              span_id: "aabbccddeeff0011",
              parent_span_id: null,
              name: "polyweb.provider",
              stage: "Provider request",
              kind: "client",
              provider,
              started_at: "2026-09-29T09:15:00.000000Z",
              duration_ms: 10,
              outcome: "success",
              error: null,
              events: [],
            },
          ],
        })
      ) as unknown as { stages: Array<Record<string, unknown>> }

      expect(detail.stages[0]?.providerId).toBeNull()
    }
  })
})

/**
 * TASK-000063 activity identity: backend snake_case
 * (`user_id`, `actor_type`, `actor_id`, `username`, `first_name`,
 * `last_name`, `email`) decodes into the optional actor
 * (`kind`/`displayName`/`email`).
 * Human rows resolve full name → username; API-key rows stay
 * key-identified even with stray profile values; legacy rows without actor
 * payload stay quiet with a null actor.
 */
describe("mapTraceSummary actor identity", () => {
  it("decodes a human actor by display name and ignores any email on the wire", () => {
    const actor = mapTraceSummary(
      traceSummaryFixture({
        actor_type: "human",
        actor_id: "actor-123",
        user_id: "user-456",
        username: "jdoe",
        first_name: "Jane",
        last_name: "Doe",
        email: "jane@example.com",
      })
    )?.actor

    expect(actor).toEqual({
      kind: "human",
      actorId: "actor-123",
      displayName: "Jane Doe",
      apiKeyName: null,
      apiKeyPrefix: null,
    })
  })

  it("falls back to user_id when actor_id is absent on a human row", () => {
    const actor = mapTraceSummary(
      traceSummaryFixture({
        actor_type: "human",
        actor_id: "   ",
        user_id: "user-456",
      })
    )?.actor

    expect(actor).toEqual({
      kind: "human",
      actorId: "user-456",
      displayName: null,
      apiKeyName: null,
      apiKeyPrefix: null,
    })
  })

  it("decodes payloads that carry no email at all", () => {
    const summary = mapTraceSummary(
      traceSummaryFixture({ actor_type: "human", first_name: "Jane", last_name: "Doe" })
    )

    expect(summary?.actor).toMatchObject({ kind: "human", displayName: "Jane Doe" })
    expect(summary?.actor).not.toHaveProperty("email")
  })

  it("resolves partial personal names without inventing missing parts", () => {
    expect(
      mapTraceSummary(
        traceSummaryFixture({ actor_type: "human", first_name: "Jane" })
      )?.actor.displayName
    ).toBe("Jane")
    expect(
      mapTraceSummary(traceSummaryFixture({ actor_type: "human", last_name: "Doe" }))
        ?.actor.displayName
    ).toBe("Doe")
  })

  it("falls back to username when no personal name is recorded", () => {
    const actor = mapTraceSummary(
      traceSummaryFixture({
        actor_type: "human",
        username: "jdoe",
      })
    )?.actor

    expect(actor).toMatchObject({ kind: "human", displayName: "jdoe" })
  })

  it("never turns an email into a display name", () => {
    const actor = mapTraceSummary(
      traceSummaryFixture({ actor_type: "human", email: "jane@example.com" })
    )?.actor

    expect(actor).toEqual({
      kind: "human",
      actorId: null,
      displayName: null,
      apiKeyName: null,
      apiKeyPrefix: null,
    })
  })

  it("trims blank name parts and treats whitespace-only names as missing", () => {
    expect(
      mapTraceSummary(
        traceSummaryFixture({
          actor_type: "human",
          first_name: "  Jane  ",
          last_name: "   ",
          username: "jdoe",
        })
      )?.actor.displayName
    ).toBe("Jane")
    expect(
      mapTraceSummary(
        traceSummaryFixture({
          actor_type: "human",
          first_name: "   ",
          last_name: "  ",
          username: "   ",
        })
      )?.actor.displayName
    ).toBeNull()
  })

  it("decodes the API key name and prefix of an API-key actor", () => {
    const actor = mapTraceSummary(
      traceSummaryFixture({
        actor_type: "project_api_key",
        actor_id: "key-123",
        api_key_name: "test-key",
        api_key_prefix: "pw_live_ab12",
      })
    )?.actor

    expect(actor).toEqual({
      kind: "project_api_key",
      actorId: null,
      displayName: null,
      apiKeyName: "test-key",
      apiKeyPrefix: "pw_live_ab12",
    })
  })

  it("keeps API-key rows key-identified even with stray human profile values", () => {
    const actor = mapTraceSummary(
      traceSummaryFixture({
        actor_type: "project_api_key",
        actor_id: "key-123",
        user_id: "user-456",
        username: "jdoe",
        first_name: "Jane",
        last_name: "Doe",
        email: "jane@example.com",
        api_key_name: "test-key",
        api_key_prefix: "pw_live_ab12",
      })
    )?.actor

    expect(actor).toEqual({
      kind: "project_api_key",
      actorId: null,
      displayName: null,
      apiKeyName: "test-key",
      apiKeyPrefix: "pw_live_ab12",
    })
  })

  it("decodes API-key rows of older payloads or deleted keys with null key fields", () => {
    const withoutFields = mapTraceSummary(
      traceSummaryFixture({ actor_type: "project_api_key", actor_id: "key-123" })
    )?.actor
    const nullFields = mapTraceSummary(
      traceSummaryFixture({
        actor_type: "project_api_key",
        api_key_name: null,
        api_key_prefix: null,
      })
    )?.actor
    const wrongTypes = mapTraceSummary(
      traceSummaryFixture({
        actor_type: "project_api_key",
        api_key_name: 42,
        api_key_prefix: "  ",
      })
    )?.actor
    const expected = {
      kind: "project_api_key",
      actorId: null,
      displayName: null,
      apiKeyName: null,
      apiKeyPrefix: null,
    }

    expect(withoutFields).toEqual(expected)
    expect(nullFields).toEqual(expected)
    expect(wrongTypes).toEqual(expected)
  })

  it("ignores API key fields on human rows", () => {
    const actor = mapTraceSummary(
      traceSummaryFixture({
        actor_type: "human",
        first_name: "Jane",
        api_key_name: "test-key",
        api_key_prefix: "pw_live_ab12",
      })
    )?.actor

    expect(actor).toEqual({
      kind: "human",
      actorId: null,
      displayName: "Jane",
      apiKeyName: null,
      apiKeyPrefix: null,
    })
  })

  it("keeps legacy rows without actor payload quiet with a null actor", () => {
    const summary = mapTraceSummary(traceSummaryFixture())

    expect(summary?.traceId).toBe(SUCCESS_TRACE_ID)
    expect(summary?.actor).toEqual({
      kind: null,
      actorId: null,
      displayName: null,
      apiKeyName: null,
      apiKeyPrefix: null,
    })
  })

  it("drops unknown actor types to null kind without failing the row", () => {
    const summary = mapTraceSummary(
      traceSummaryFixture({ actor_type: "service_account", first_name: "Jane" })
    )

    expect(summary?.traceId).toBe(SUCCESS_TRACE_ID)
    expect(summary?.actor.kind).toBeNull()
  })

  it("drops wrong-typed actor fields to null without failing the row", () => {
    const summary = mapTraceSummary(
      traceSummaryFixture({
        actor_type: 42,
        actor_id: 123,
        user_id: {},
        username: 42,
        first_name: 42,
        last_name: [],
        email: 42,
      })
    )

    expect(summary?.traceId).toBe(SUCCESS_TRACE_ID)
    expect(summary?.actor).toEqual({
      kind: null,
      actorId: null,
      displayName: null,
      apiKeyName: null,
      apiKeyPrefix: null,
    })
  })

  it("carries the decoded actor through mapTraceDetail", () => {
    const detail = mapTraceDetail(
      traceDetailFixture({
        actor_type: "human",
        actor_id: "actor-123",
        user_id: "user-456",
        username: "jdoe",
        first_name: "Jane",
        last_name: "Doe",
      })
    )

    expect(detail.traceId).toBe(SUCCESS_TRACE_ID)
    expect(detail.actor).toEqual({
      kind: "human",
      actorId: "actor-123",
      displayName: "Jane Doe",
      apiKeyName: null,
      apiKeyPrefix: null,
    })
  })

  it("carries the API key name and prefix through mapTraceDetail", () => {
    const detail = mapTraceDetail(
      traceDetailFixture({
        actor_type: "project_api_key",
        api_key_name: "test-key",
        api_key_prefix: "pw_live_ab12",
      })
    )

    expect(detail.actor).toMatchObject({
      kind: "project_api_key",
      apiKeyName: "test-key",
      apiKeyPrefix: "pw_live_ab12",
    })
  })
})

/**
 * A FETCH trace stored by an old backend bug: the root span has `started_at`
 * AFTER `ended_at` (duration 0) while its children are correct. The detail
 * must scale to the envelope of all spans instead of the broken root.
 */
describe("mapTraceDetail inconsistent root", () => {
  const at = (seconds: string) => `2026-10-01T10:00:${seconds}Z`
  const span = (
    id: string,
    parent: string | null,
    name: string,
    start: string,
    end: string,
    durationMs: number,
    extra: Record<string, unknown> = {}
  ) => ({
    span_id: id.padEnd(16, "0"),
    parent_span_id: parent === null ? null : parent.padEnd(16, "0"),
    name,
    stage: name,
    kind: "internal",
    started_at: at(start),
    ended_at: at(end),
    duration_ms: durationMs,
    outcome: "success",
    error: null,
    events: [],
    ...extra,
  })

  function brokenRootDetail() {
    return mapTraceDetail(
      traceDetailFixture({
        operation: "fetch",
        started_at: at("20.568000"),
        duration_ms: 0,
        spans: [
          span("aa", null, "POST /fetch", "20.568000", "19.352000", 0, { kind: "server" }),
          span("bb", "aa", "polyweb.route", "18.888000", "18.922000", 34),
          span("cc", "aa", "polyweb.provider", "18.923000", "19.318000", 394, {
            kind: "client",
            provider: "keenable",
          }),
          span("dd", "aa", "polyweb.results", "19.351000", "19.351000", 0),
          span("ee", "aa", "polyweb.response", "19.352000", "19.352000", 1),
        ],
      })
    )
  }

  it("scales the total to the envelope of all spans instead of the root duration", () => {
    const detail = brokenRootDetail()

    expect(detail.totalMs).toBe(464)
    expect(detail.durationMs).toBe(464)
  })

  it("moves the trace start to the earliest consistent span, ignoring the broken root start", () => {
    const detail = brokenRootDetail()

    expect(detail.startedAt).toBe(at("18.888000"))
  })

  it("places every stage offset inside the envelope and spans the root over it", () => {
    const stages = brokenRootDetail().stages
    const byName = new Map(stages.map((stage) => [stage.name, stage]))

    expect(byName.get("polyweb.route")).toMatchObject({ offsetMs: 0, durationMs: 34 })
    expect(byName.get("polyweb.provider")).toMatchObject({ offsetMs: 35, durationMs: 394 })
    expect(byName.get("POST /fetch")).toMatchObject({ offsetMs: 0, durationMs: 464 })
    for (const stage of stages) {
      expect(stage.offsetMs).toBeGreaterThanOrEqual(0)
      expect(stage.offsetMs + stage.durationMs).toBeLessThanOrEqual(464 + 1)
    }
  })

  it("derives the before/active/after breakdown from the corrected envelope", () => {
    const detail = brokenRootDetail()
    const attempts = deriveProviderAttempts(detail.stages, detail.provider)
    const summary = deriveTraceLatencySummary(attempts, detail.totalMs)

    expect(summary.providerActiveMs).toBe(394)
    expect(summary.beforeProvidersMs).toBe(35)
    expect(summary.afterProvidersMs).toBe(35)
  })

  it("keeps a healthy trace untouched", () => {
    const healthy = mapTraceDetail(traceDetailFixture())

    expect(healthy.durationMs).toBe(248)
    expect(healthy.totalMs).toBe(248)
    expect(healthy.startedAt).toBe("2026-09-29T09:15:00.000000Z")
  })

  it("extends a consistent root that is shorter than the work under it", () => {
    const detail = mapTraceDetail(
      traceDetailFixture({
        started_at: at("10.000000"),
        duration_ms: 50,
        spans: [
          span("aa", null, "POST /search", "10.000000", "10.050000", 50, { kind: "server" }),
          span("bb", "aa", "polyweb.provider", "10.010000", "10.300000", 290, {
            provider: "keenable",
          }),
        ],
      })
    )

    expect(detail.totalMs).toBe(300)
    expect(detail.durationMs).toBe(300)
    expect(detail.stages.find((stage) => stage.name === "POST /search")).toMatchObject({
      offsetMs: 0,
      durationMs: 300,
    })
  })

  it("decodes valid trace, output, and result cache provenance fields and drops malformed values", () => {
    const valid = mapTraceDetail(traceDetailFixture({
      cache_hit_tier: "semantic", cached_at: "2026-12-10T01:00:00Z", cache_age_seconds: 120,
      cache_ttl_remaining_seconds: 1800, cache_category: "semi_static", cache_savings_usd: "0.0050",
      cache_bypass_reason: "pii_detected", cache_similarity: 0.94, cache_source_provider: "brave", cache_mode: "auto",
      output: {
        kind: "search_results", query: "q", cache_hit_tier: "semantic", cached_at: "2026-12-10T01:00:00Z", cache_age_seconds: 120, cache_category: "semi_static",
        results: [{ title: "Hit", url: "https://example.com", snippet: "s", source: "brave", score: 0.9, cached: true, cache_tier: "semantic", cached_at: "2026-12-10T01:00:00Z", cache_age_seconds: 120 }],
      },
    }))
    expect(valid).toMatchObject({
      cacheHitTier: "semantic", cacheAgeSeconds: 120, cacheTtlRemainingSeconds: 1800, cacheCategory: "semi_static",
      cacheSavingsUsd: 0.005, cacheBypassReason: "pii_detected", cacheSimilarity: 0.94, cacheSourceProvider: "brave", cacheMode: "auto",
    })
    if (valid.output?.kind !== "search_results") throw new Error("expected search output")
    expect(valid.output.results[0]).toMatchObject({ cached: true, cacheTier: "semantic", cacheAgeSeconds: 120 })

    const invalid = mapTraceSummary(traceSummaryFixture({
      cache_hit_tier: "bogus", cache_category: "unknown", cache_savings_usd: "-1",
      cache_similarity: 1.5, cache_mode: "invalid", cache_age_seconds: -5,
    }))
    expect([invalid?.cacheHitTier, invalid?.cacheCategory, invalid?.cacheSavingsUsd, invalid?.cacheSimilarity, invalid?.cacheMode, invalid?.cacheAgeSeconds]).toEqual([undefined, undefined, undefined, undefined, undefined, undefined])

    const zeros = mapTraceSummary(traceSummaryFixture({ cache_age_seconds: 0, cache_ttl_remaining_seconds: 0, cache_similarity: 0 }))
    expect([zeros?.cacheAgeSeconds, zeros?.cacheTtlRemainingSeconds, zeros?.cacheSimilarity]).toEqual([0, 0, 0])
  })
})
