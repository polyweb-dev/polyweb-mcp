import { describe, expect, it } from "vitest"
import { readableMessage } from "./readableMessage"

describe("readableMessage", () => {
  it("keeps a short message on one line", () => {
    expect(readableMessage("  connection\n refused  ", "Failed")).toBe("connection refused")
  })

  it("falls back for empty text and raw JSON dumps", () => {
    expect(readableMessage(null, "Failed")).toBe("Failed")
    expect(readableMessage("   ", "Failed")).toBe("Failed")
    expect(readableMessage('{"detail":[{"loc":["body"]}]}', "Failed")).toBe("Failed")
    expect(readableMessage('[{"msg":"bad"}]', "Failed")).toBe("Failed")
  })

  it("preserves bracket-prefixed error diagnostics and scrubbed DSN prefixes", () => {
    expect(readableMessage("[DSN] connection timed out", "Failed")).toBe("[DSN] connection timed out")
    expect(readableMessage("[Errno 111] Connection refused", "Failed")).toBe("[Errno 111] Connection refused")
    expect(readableMessage("[SSL: CERTIFICATE_VERIFY_FAILED] cert expired", "Failed")).toBe("[SSL: CERTIFICATE_VERIFY_FAILED] cert expired")
    expect(readableMessage("[2003] Can't connect to MySQL server", "Failed")).toBe("[2003] Can't connect to MySQL server")
  })

  it("cuts long text with an ellipsis", () => {
    const out = readableMessage("x".repeat(500), "Failed", 20)
    expect(out).toHaveLength(20)
    expect(out.endsWith("…")).toBe(true)
  })
})
