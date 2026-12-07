/**
 * The stub history stores in place of a value too large to keep (over 64 KB):
 * its size and a hash, not the value.
 */
export type TruncatedValue = {
  truncated: true
  sha256: string
  bytes: number
}

/** Whether a recorded value is the stub for a value too large to keep. */
export function isTruncatedValue(value: unknown): value is TruncatedValue {
  return (
    typeof value === "object" &&
    value !== null &&
    "truncated" in value &&
    value.truncated === true &&
    "bytes" in value &&
    typeof value.bytes === "number"
  )
}

/**
 * One recorded old or new value as short text: "empty" for no value, the
 * size for a value too large to keep, strings as they are, and anything else
 * as JSON.
 */
export function formatChangeValue(value: unknown): string {
  if (value === null || value === undefined) {
    return "empty"
  }
  if (isTruncatedValue(value)) {
    return `(large value, ${value.bytes.toLocaleString()} bytes)`
  }
  if (typeof value === "string") {
    return value
  }
  return JSON.stringify(value)
}
