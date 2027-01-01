import type {
  ToolCallHighlightRead,
  ToolCallRead,
  ToolInputRead,
} from "@/client"
import { parseJson } from "@/lib/json"
import { formatDuration } from "@/lib/triage"

/** Shown for a null, missing or empty result value. */
export const EMPTY_CELL = "-"

/** How many lines of a query show before it collapses. */
const INPUT_COLLAPSED_LINES = 6
/** How many characters of a query show before it collapses. */
const INPUT_COLLAPSED_CHARS = 480
/** Longest single-line input shown inside its pill. */
const INPUT_PILL_CHARS = 96

/** One named value, shown as a row of a key-value list. */
export interface ResultField {
  label: string
  /** Where the value sits in the stored result. */
  path: string
  value: string
}

/** One row of a highlighted table, keyed by column. */
export interface ResultRow {
  key: string
  cells: Record<string, string>
}

/** The highlighted rows of one list in a result. */
export interface ResultTable {
  /** Path of the list the rows come from. */
  path: string
  columns: string[]
  rows: ResultRow[]
}

/** The highlights of a cited call, split by how they are shown. */
export interface HighlightView {
  tables: ResultTable[]
  fields: ResultField[]
}

/** How an input is laid out: in a pill, or as a block that may collapse. */
export interface InputView {
  text: string
  inline: boolean
  collapsible: boolean
}

type JsonObject = Record<string, unknown>

function isObject(value: unknown): value is JsonObject {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function isScalar(value: unknown): value is string | number | boolean | null {
  return (
    value === null || ["string", "number", "boolean"].includes(typeof value)
  )
}

function countLabel(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`
}

/**
 * A result value as one line of plain text, never as JSON. Nested objects are
 * spelled out as `name: value` pairs one level deep and counted below that.
 */
export function formatResultValue(value: unknown, depth = 0): string {
  if (value === undefined || value === null || value === "") {
    return EMPTY_CELL
  }
  if (isScalar(value)) {
    return String(value)
  }
  if (Array.isArray(value)) {
    if (value.length === 0) {
      return EMPTY_CELL
    }
    return value.every(isScalar)
      ? value.map((item) => formatResultValue(item)).join(", ")
      : countLabel(value.length, "item")
  }
  if (!isObject(value)) {
    return String(value)
  }
  const entries = Object.entries(value)
  if (entries.length === 0) {
    return EMPTY_CELL
  }
  if (depth > 0) {
    return countLabel(entries.length, "field")
  }
  return entries
    .map(([key, item]) => `${key}: ${formatResultValue(item, depth + 1)}`)
    .join(", ")
}

/**
 * Splits a result path into its keys and indexes, such as `$[2].src_ip` into
 * `[2, "src_ip"]`. Quoted keys keep dots: `$['a.b']` is one key.
 */
export function parseResultPath(path: string): (string | number)[] {
  const tokens: (string | number)[] = []
  const pattern = /\[(-?\d+)\]|\[(['"])((?:\\.|(?!\2).)*)\2\]|([^.[\]$]+)/g
  for (const match of path.matchAll(pattern)) {
    if (match[1] !== undefined) {
      tokens.push(Number(match[1]))
    } else if (match[3] !== undefined) {
      tokens.push(match[3].replace(/\\(.)/g, "$1"))
    } else if (match[4] !== undefined) {
      tokens.push(match[4])
    }
  }
  return tokens
}

function pathLabel(tokens: readonly (string | number)[]): string {
  return tokens
    .map((token, index) => {
      if (typeof token === "number") {
        return `[${token}]`
      }
      return index === 0 ? token : `.${token}`
    })
    .join("")
}

/** The last key of a path, with the index when it points into a list. */
function shortLabel(tokens: readonly (string | number)[]): string {
  const lastKey = tokens.findLastIndex((token) => typeof token === "string")
  return pathLabel(tokens.slice(Math.max(lastKey, 0))) || "Result"
}

function toCells(row: JsonObject): Record<string, string> {
  return Object.fromEntries(
    Object.entries(row).map(([key, value]) => [key, formatResultValue(value)])
  )
}

function toFields(path: string, cells: Record<string, string>): ResultField[] {
  return Object.entries(cells).map(([label, value]) => ({
    label,
    path: `${path}['${label}']`,
    value,
  }))
}

function toTable(
  path: string,
  rows: Map<string, Record<string, string>>
): ResultTable {
  const columns = new Set([...rows.values()].flatMap(Object.keys))
  return {
    path,
    columns: [...columns],
    rows: [...rows].map(([key, cells]) => ({ key, cells })),
  }
}

function disambiguate(fields: ResultField[]): ResultField[] {
  const counts = new Map<string, number>()
  for (const field of fields) {
    counts.set(field.label, (counts.get(field.label) ?? 0) + 1)
  }
  return fields.map((field) =>
    (counts.get(field.label) ?? 0) > 1
      ? { ...field, label: pathLabel(parseResultPath(field.path)) }
      : field
  )
}

/**
 * Lays out the highlighted parts of a result by their shape alone. Rows of a
 * list, and fields of its rows, become one table per list; objects and single
 * values become named fields. A table of one row is turned into fields, which
 * read better than a one-line table.
 */
export function buildHighlightView(
  highlights: readonly ToolCallHighlightRead[]
): HighlightView {
  const lists = new Map<string, Map<string, Record<string, string>>>()
  const fields: ResultField[] = []

  function addRow(
    list: string,
    index: number,
    cells: Record<string, string>
  ): void {
    const rows = lists.get(list) ?? new Map<string, Record<string, string>>()
    const key = `${list}[${index}]`
    rows.set(key, { ...rows.get(key), ...cells })
    lists.set(list, rows)
  }

  for (const { path, value } of highlights) {
    const tokens = parseResultPath(path)
    const position = tokens.findLastIndex((token) => typeof token === "number")
    const index = tokens[position]
    const list = pathLabel(tokens.slice(0, Math.max(position, 0)))
    const rest = tokens.slice(position + 1)
    if (typeof index === "number" && rest.length > 0) {
      addRow(list, index, { [pathLabel(rest)]: formatResultValue(value) })
    } else if (typeof index === "number" && isObject(value)) {
      addRow(list, index, toCells(value))
    } else if (
      Array.isArray(value) &&
      value.length > 0 &&
      value.every(isObject)
    ) {
      for (const [itemIndex, item] of value.entries()) {
        addRow(pathLabel(tokens), itemIndex, toCells(item))
      }
    } else if (isObject(value)) {
      fields.push(...toFields(path, toCells(value)))
    } else {
      fields.push({
        label: shortLabel(tokens),
        path,
        value: formatResultValue(value),
      })
    }
  }

  const tables: ResultTable[] = []
  const rowFields: ResultField[] = []
  for (const [path, rows] of lists) {
    if (rows.size > 1) {
      tables.push(toTable(path, rows))
      continue
    }
    for (const [rowPath, cells] of rows) {
      rowFields.push(...toFields(rowPath, cells))
    }
  }
  return { tables, fields: disambiguate([...rowFields, ...fields]) }
}

/** Columns in which at least one row has a value, in their first-seen order. */
export function filledColumns(table: ResultTable): string[] {
  const filled = table.columns.filter((column) =>
    table.rows.some((row) => (row.cells[column] ?? EMPTY_CELL) !== EMPTY_CELL)
  )
  return filled.length > 0 ? filled : table.columns
}

/** A list or object sent as an argument, as readable text instead of JSON. */
function readableInput(value: string): string {
  if (!/^\s*[[{]/.test(value)) {
    return value
  }
  let parsed: unknown
  try {
    parsed = parseJson(value)
  } catch {
    // Not JSON, or JSON cut to the stored size.
    return value
  }
  if (Array.isArray(parsed) && parsed.length > 0) {
    return parsed.every(isScalar)
      ? parsed.map((item) => String(item)).join(", ")
      : parsed.map((item) => formatResultValue(item)).join("\n")
  }
  if (isObject(parsed) && Object.keys(parsed).length > 0) {
    return Object.entries(parsed)
      .map(([key, item]) => `${key}: ${formatResultValue(item)}`)
      .join("\n")
  }
  return value
}

/** Decides how a stored query or input is laid out. */
export function buildInputView(input: ToolInputRead): InputView {
  const text = readableInput(input.value).trim()
  const lines = text.split("\n").length
  return {
    text,
    inline: lines === 1 && text.length <= INPUT_PILL_CHARS,
    collapsible:
      lines > INPUT_COLLAPSED_LINES || text.length > INPUT_COLLAPSED_CHARS,
  }
}

/** A call's duration, such as `420 ms`, `2.4 s` or `1m 42s`. */
export function formatCallDuration(durationMs: number): string {
  if (durationMs < 1_000) {
    return `${Math.round(durationMs)} ms`
  }
  if (durationMs < 60_000) {
    return `${Number((durationMs / 1_000).toFixed(1))} s`
  }
  return formatDuration(durationMs / 1_000)
}

/** The size of a table result, said next to the agent's own summary. */
export function resultSizeLabel(call: ToolCallRead): string | null {
  if (call.status !== "completed") {
    return null
  }
  if (call.result_kind === "empty") {
    return "No results"
  }
  return call.result_kind === "table" && call.result_size !== null
    ? `${countLabel(call.result_size, "row")} returned`
    : null
}

/** What the audit view says about a stored result that was cut, if it was. */
export function truncatedResultNote(
  call: ToolCallRead,
  result: unknown
): string | null {
  if (!call.result_truncated) {
    return null
  }
  if (
    Array.isArray(result) &&
    call.result_size !== null &&
    result.length < call.result_size
  ) {
    return `Cut to the first ${result.length} of ${countLabel(call.result_size, "row")}`
  }
  return "Cut to the stored size"
}
