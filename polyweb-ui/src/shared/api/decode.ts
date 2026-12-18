/**
 * Generic decoding helpers for payloads read as `unknown`.
 *
 * Decoders build their output from these readers field by field, so a field
 * the client did not name never reaches a view model.
 */

export type JsonRecord = Record<string, unknown>

/** Return the value as a plain object, or `null`. */
export function asRecord(value: unknown): JsonRecord | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as JsonRecord)
    : null
}

/** Return a string field, or `null` when absent or not a string. */
export function readString(record: JsonRecord, key: string): string | null {
  const value = record[key]
  return typeof value === "string" ? value : null
}

/** Return an integer field, or `null`. */
export function readInt(record: JsonRecord, key: string): number | null {
  const value = record[key]
  return typeof value === "number" && Number.isInteger(value) ? value : null
}

/** Return whether a field is exactly `true`. */
export function readFlag(record: JsonRecord, key: string): boolean {
  return record[key] === true
}

/** Return the members of a field drawn from one closed set, in set order. */
export function readMembers<T extends string>(
  record: JsonRecord,
  key: string,
  allowed: readonly T[]
): T[] {
  const value = record[key]
  if (!Array.isArray(value)) return []
  return allowed.filter((member) => value.includes(member))
}

/** Return a field when it is one member of a closed set, else `null`. */
export function readEnum<T extends string>(
  record: JsonRecord,
  key: string,
  allowed: readonly T[]
): T | null {
  const value = record[key]
  return allowed.find((member) => member === value) ?? null
}

/** Decode a list payload; rows that do not decode are dropped. */
export function decodeList<T>(
  payload: unknown,
  decode: (value: unknown) => T | null,
  what: string
): T[] {
  if (!Array.isArray(payload)) throw new Error(`${what} is not a list`)
  const rows: T[] = []
  for (const value of payload) {
    const row = decode(value)
    if (row !== null) rows.push(row)
  }
  return rows
}

/** Decode one object payload or throw. */
export function decodeOne<T>(
  payload: unknown,
  decode: (value: unknown) => T | null,
  what: string
): T {
  const row = decode(payload)
  if (row === null) throw new Error(`${what} could not be read`)
  return row
}

/** A decoder's draft: every field present, `undefined` where the wire value was rejected. */
export type Built<T> = { [K in keyof T]: T[K] | undefined }

/** Build a closed shape field by field; any rejected field (`undefined`) rejects the whole row. */
export function decodeShape<T extends object>(raw: unknown, build: (record: JsonRecord) => Built<T>): T | null {
  const row = asRecord(raw), out = row ? build(row) : null
  return out && !Object.values(out).includes(undefined) ? (out as T) : null
}

/** Turn a reader's `null` (absent or mistyped) into `undefined`, so `decodeShape` rejects the row. */
export const req = <T>(value: T | null): T | undefined => (value === null ? undefined : value)

/** Return a boolean field, or `undefined`. */
export const readBool = (record: JsonRecord, key: string): boolean | undefined =>
  typeof record[key] === "boolean" ? record[key] : undefined

/** Return a finite number in `[0, max]`, or `undefined`. */
export const readNonNegNum = (record: JsonRecord, key: string, max = Number.POSITIVE_INFINITY): number | undefined => {
  const value = record[key]
  return typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= max ? value : undefined
}

/** Read a nullable field: `null` when absent or null, else the inner reader's result. */
export const readOpt = <T>(record: JsonRecord, key: string, read: (r: JsonRecord, k: string) => T | undefined): T | null | undefined =>
  record[key] == null ? null : read(record, key)

/** Return a nullable string field: `null` when absent, `undefined` when mistyped. */
export const optStr = (record: JsonRecord, key: string): string | null | undefined => readOpt(record, key, (r, k) => req(readString(r, k)))
