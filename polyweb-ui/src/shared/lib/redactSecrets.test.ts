import { describe, expect, it } from "vitest"
import { redactSecrets } from "./redactSecrets"

const SECRET = "sk-or/v1+secret=key"
const ENCODED = encodeURIComponent(SECRET)

describe("redactSecrets", () => {
  it("scrubs the literal and URL-encoded secret", () => {
    expect(redactSecrets(`upstream rejected ${SECRET} (sent as ${ENCODED})`, [SECRET])).toBe("upstream rejected [redacted] (sent as [redacted])")
  })

  it("scrubs lowercase percent-encoded and slash-preserving variants", () => {
    const lower = ENCODED.toLowerCase(), slashKept = ENCODED.replace(/%2F/gi, "/")
    expect(redactSecrets(`err ${lower} and ${slashKept}`, [SECRET])).toBe("err [redacted] and [redacted]")
  })

  it("trims secrets, ignores blank ones, and treats regex characters literally", () => {
    expect(redactSecrets("a.b*c and axbyc", ["  a.b*c  ", "", "   "])).toBe("[redacted] and axbyc")
    expect(redactSecrets("nothing to hide", [])).toBe("nothing to hide")
    expect(redactSecrets("nothing to hide", [" "])).toBe("nothing to hide")
  })
})
