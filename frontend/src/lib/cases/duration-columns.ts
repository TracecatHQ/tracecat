const DURATION_COLUMN_PREFIX = "duration:"

/**
 * The most duration definition IDs a case search can name. Mirrors
 * `MAX_DURATION_DEFINITION_IDS` in `tracecat/cases/constants.py`; past it,
 * omit the list and the API computes every definition.
 */
export const MAX_DURATION_DEFINITION_IDS = 100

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
