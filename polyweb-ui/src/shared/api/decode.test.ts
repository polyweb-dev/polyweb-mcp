import { describe, expect, it } from "vitest"
import {
  asRecord, decodeList, decodeOne, decodeShape, optStr, readBool, readEnum, readFlag, readInt, readMembers, readNonNegNum, readOpt, readString, req,
} from "./decode"

describe("decode helpers", () => {
  it("read only well-typed fields", () => {
    const record = { s: "x", n: 2, f: 1.5, t: true, e: "b", list: ["b", "z", "a"] }
    expect(asRecord([])).toBeNull()
    expect(readString(record, "s")).toBe("x")
    expect(readString(record, "n")).toBeNull()
    expect(readInt(record, "n")).toBe(2)
    expect(readInt(record, "f")).toBeNull()
    expect(readFlag(record, "t")).toBe(true)
    expect(readFlag(record, "s")).toBe(false)
    expect(readEnum(record, "e", ["a", "b"])).toBe("b")
    expect(readEnum(record, "s", ["a", "b"])).toBeNull()
    expect(readMembers(record, "list", ["a", "b"])).toEqual(["a", "b"])
  })

  it("decode lists and single objects", () => {
    const decode = (value: unknown) => (typeof value === "number" ? value : null)
    expect(decodeList([1, "x", 2], decode, "numbers")).toEqual([1, 2])
    expect(() => decodeList({}, decode, "numbers")).toThrow("numbers is not a list")
    expect(decodeOne(3, decode, "number")).toBe(3)
    expect(() => decodeOne("x", decode, "number")).toThrow()
  })

  it("read optional, boolean, and bounded number fields for closed shapes", () => {
    const record = { t: false, n: 0.5, neg: -1, inf: Number.POSITIVE_INFINITY, s: "x", empty: null }
    expect(req(null)).toBeUndefined()
    expect(req(0)).toBe(0)
    expect(readBool(record, "t")).toBe(false)
    expect(readBool(record, "s")).toBeUndefined()
    expect(readNonNegNum(record, "n")).toBe(0.5)
    expect(readNonNegNum(record, "n", 0.25)).toBeUndefined()
    expect(readNonNegNum(record, "neg")).toBeUndefined()
    expect(readNonNegNum(record, "inf")).toBeUndefined()
    expect(readOpt(record, "empty", readNonNegNum)).toBeNull()
    expect(readOpt(record, "missing", readNonNegNum)).toBeNull()
    expect(readOpt(record, "neg", readNonNegNum)).toBeUndefined()
    expect(optStr(record, "s")).toBe("x")
    expect(optStr(record, "empty")).toBeNull()
    expect(optStr(record, "n")).toBeUndefined()
  })

  it("decode a closed shape only when every field reads", () => {
    const decode = (raw: unknown) => decodeShape<{ name: string; on: boolean }>(raw, (r) => ({ name: req(readString(r, "name")), on: readBool(r, "on") }))
    expect(decode({ name: "a", on: true, extra: 1 })).toEqual({ name: "a", on: true })
    expect(decode({ name: "a", on: "yes" })).toBeNull()
    expect(decode([])).toBeNull()
  })
})
