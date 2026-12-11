const DURATION_COLUMN_PREFIX = "duration:"

/** The case table column ID for a duration definition. */
export function durationColumnId(definitionId: string): string {
  return `${DURATION_COLUMN_PREFIX}${definitionId}`
}

/**
 * The duration definition ID a case table column shows, or null if the
 * column isn't a duration column.
 */
export function parseDurationColumnId(columnId: string): string | null {
  if (!columnId.startsWith(DURATION_COLUMN_PREFIX)) {
    return null
  }
  return columnId.slice(DURATION_COLUMN_PREFIX.length)
}
