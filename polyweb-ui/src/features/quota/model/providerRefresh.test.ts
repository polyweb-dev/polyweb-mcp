import { afterEach, describe, expect, it, vi } from "vitest"
import {
  NO_CREDENTIAL,
  NO_USAGE_ENDPOINT,
  bodyOf,
  skippedFor,
  syncText,
  withTimeout,
} from "./providerRefresh"

afterEach(() => {
  vi.useRealTimers()
})

describe("withTimeout", () => {
  it("resolves with the underlying value and clears its timer", async () => {
    vi.useFakeTimers()
    const result = await withTimeout(Promise.resolve({ status: "synced" }))
    expect(result).toEqual({ status: "synced" })
    expect(vi.getTimerCount()).toBe(0)
  })

  it("rejects with a timeout error when the promise hangs", async () => {
    vi.useFakeTimers()
    const pending = withTimeout(new Promise(() => {}))
    const rejection = expect(pending).rejects.toThrow("Refresh timed out")
    await vi.advanceTimersByTimeAsync(20_000)
    await rejection
  })

  it("propagates Error rejections and clears its timer", async () => {
    vi.useFakeTimers()
    const failure = new Error("network down")
    await expect(withTimeout(Promise.reject(failure))).rejects.toBe(failure)
    expect(vi.getTimerCount()).toBe(0)
  })

  it("wraps non-Error rejections with a generic refresh error", async () => {
    vi.useFakeTimers()
    await expect(withTimeout(Promise.reject("raw failure"))).rejects.toThrow("Refresh failed")
    expect(vi.getTimerCount()).toBe(0)
  })
})

describe("bodyOf", () => {
  it("returns an object record unchanged and falls back to an empty object for non-objects", () => {
    const body = { status: "synced" }
    expect(bodyOf(body)).toBe(body)
    expect(bodyOf(null)).toEqual({})
    expect(bodyOf(undefined)).toEqual({})
    expect(bodyOf("synced")).toEqual({})
    expect(bodyOf(42)).toEqual({})
  })
})

describe("skippedFor", () => {
  it("matches only when status is skipped and reason matches", () => {
    expect(skippedFor({ status: "skipped", reason: NO_USAGE_ENDPOINT }, NO_USAGE_ENDPOINT)).toBe(true)
    expect(skippedFor({ status: "skipped", reason: NO_CREDENTIAL }, NO_CREDENTIAL)).toBe(true)
    expect(skippedFor({ status: "skipped", reason: "cadence" }, NO_USAGE_ENDPOINT)).toBe(false)
    expect(skippedFor({ status: "failed", reason: NO_USAGE_ENDPOINT }, NO_USAGE_ENDPOINT)).toBe(false)
    expect(skippedFor({ status: "synced", reason: NO_USAGE_ENDPOINT }, NO_USAGE_ENDPOINT)).toBe(false)
    expect(skippedFor(null, NO_USAGE_ENDPOINT)).toBe(false)
  })
})

describe("syncText", () => {
  it("reports Updated for synced replies regardless of extra fields", () => {
    expect(syncText({ status: "synced" })).toBe("Updated")
    expect(syncText({ status: "synced", reason: "cadence", error_code: "adapter_unavailable" })).toBe("Updated")
  })

  it.each([
    ["no_credential", "Add a system key to see usage"],
    ["no_adapter", "Provider unavailable right now"],
    ["no_usage_endpoint", "This provider does not report usage"],
    ["no_native_pool", "No usage data for this provider"],
    ["credential_store_unavailable", "Usage service unavailable, try again"],
    ["no_limit_service", "Usage service unavailable, try again"],
    ["no_repository", "Usage service unavailable, try again"],
    ["cadence", "Refreshed recently, try again in a minute"],
    ["lease_held", "Refresh already in progress"],
  ])("maps skipped reason %s to %s", (reason, expected) => {
    expect(syncText({ status: "skipped", reason })).toBe(expected)
  })

  it("uses skip mapping rather than error_code when status is skipped", () => {
    expect(syncText({ status: "skipped", reason: "cadence", error_code: "adapter_unavailable" }))
      .toBe("Refreshed recently, try again in a minute")
    expect(syncText({ status: "skipped", reason: "unknown", error_code: "adapter_unavailable" }))
      .toBe("Refresh failed")
    expect(syncText({ status: "skipped", reason: "" })).toBe("Refresh failed")
    expect(syncText({ status: "skipped" })).toBe("Refresh failed")
  })

  it("maps failed error codes before falling back to skip reasons or generic failure", () => {
    expect(syncText({ status: "failed", error_code: "adapter_unavailable" }))
      .toBe("The provider key could not be loaded")
    expect(syncText({ status: "failed", error_code: "adapter_unavailable", reason: "cadence" }))
      .toBe("The provider key could not be loaded")
    expect(syncText({ status: "failed", error_code: "unknown_code", reason: "cadence" }))
      .toBe("Refreshed recently, try again in a minute")
    expect(syncText({ status: "failed", error_code: "", reason: "no_credential" }))
      .toBe("Add a system key to see usage")
    expect(syncText({ status: "failed", reason: "unknown_reason" })).toBe("Refresh failed")
    expect(syncText({ status: "failed" })).toBe("Refresh failed")
  })

  it("handles missing, empty, or non-object payloads safely", () => {
    expect(syncText(null)).toBe("Refresh failed")
    expect(syncText(undefined)).toBe("Refresh failed")
    expect(syncText("synced")).toBe("Refresh failed")
    expect(syncText({})).toBe("Refresh failed")
    expect(syncText({ status: "" })).toBe("Refresh failed")
    expect(syncText({ status: 404, reason: "lease_held" })).toBe("Refresh already in progress")
  })

  it.each(["__proto__", "toString", "constructor"])(
    "ignores Object.prototype key %s on skipped and failed paths",
    (protoKey) => {
      expect(syncText({ status: "skipped", reason: protoKey })).toBe("Refresh failed")
      expect(syncText({ status: "failed", reason: protoKey })).toBe("Refresh failed")
      expect(syncText({ status: "failed", error_code: protoKey })).toBe("Refresh failed")
    },
  )
})
