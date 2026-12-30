import { duckdb, formatDialect } from "sql-formatter"
import type { TriageQueryRead } from "@/client"

/** Longest result cell shown before it is cut. */
const MAX_CELL_LENGTH = 400

/**
 * A result cell as plain text. Cells are telemetry the agent queried, so
 * they are never rendered as markup, and long values are cut.
 */
export function formatResultCell(value: unknown): string {
  if (value === null || value === undefined) {
    return ""
  }
  let text: string
  if (typeof value === "string") {
    text = value
  } else if (typeof value === "number" || typeof value === "boolean") {
    text = String(value)
  } else {
    try {
      text = JSON.stringify(value) ?? ""
    } catch {
      text = String(value)
    }
  }
  return text.length > MAX_CELL_LENGTH
    ? `${text.slice(0, MAX_CELL_LENGTH)}...`
    : text
}

/** The stored rows of a query as text, one cell per column. */
export function resultRows(query: TriageQueryRead): string[][] {
  return query.rows.map((row) =>
    query.columns.map((_, index) => formatResultCell(row[index]))
  )
}

/** "3 results", or "Showing 50 of 1,204 rows" when only part was stored. */
export function resultSummary(query: TriageQueryRead): string {
  const stored = query.rows.length
  if (query.row_count > stored) {
    return `Showing ${stored.toLocaleString()} of ${query.row_count.toLocaleString()} rows`
  }
  return `${query.row_count.toLocaleString()} ${query.row_count === 1 ? "result" : "results"}`
}

/** Longest SQL line shown as written. */
const MAX_SQL_LINE_LENGTH = 80

/**
 * A query laid out for reading. SQL the agent already broke into short lines
 * is kept as written; SQL with a long line is reformatted with one clause per
 * line. Display only: the stored SQL is never changed, and SQL the formatter
 * cannot parse is returned as written.
 */
export function formatSqlForDisplay(sql: string): string {
  const trimmed = sql.trim()
  if (trimmed.split("\n").every((line) => line.length <= MAX_SQL_LINE_LENGTH)) {
    return trimmed
  }
  try {
    return formatDialect(trimmed, { dialect: duckdb, keywordCase: "preserve" })
  } catch {
    return trimmed
  }
}

/** Indexes of the columns that are empty in every given row. */
export function emptyColumnIndexes(
  columns: readonly string[],
  rows: readonly (readonly string[])[]
): number[] {
  if (rows.length === 0) {
    return []
  }
  return columns
    .map((_, index) => index)
    .filter((index) => rows.every((row) => (row[index] ?? "") === ""))
}
