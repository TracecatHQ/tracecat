/**
 * Parse a JSON string as `unknown` instead of `any`.
 *
 * Throws a `SyntaxError` if `raw` is not valid JSON (matching `JSON.parse`).
 * Narrow the returned value with Zod, a type guard, `instanceof`, or `in`
 * checks before using it.
 */
export function parseJson(
  raw: string,
  reviver?: (this: unknown, key: string, value: unknown) => unknown
): unknown {
  return reviver ? JSON.parse(raw, reviver) : JSON.parse(raw)
}
