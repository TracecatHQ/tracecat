import type { RowClassRules } from "ag-grid-community"
import type { CaseTableRowRead, TableRowRead } from "@/client"

/**
 * Sentinel field marking a link whose source table row was deleted. The
 * backend reserves the `__tc_` prefix for internal columns and rejects user
 * columns that start with it, so this key can never collide with a table
 * column.
 */
export const UNAVAILABLE_ROW_FLAG = "__tc_unavailable"

/**
 * Sentinel field holding how many other cases link the same source row. Same
 * reserved `__tc_` prefix as {@link UNAVAILABLE_ROW_FLAG}.
 */
export const RELATED_CASE_COUNT_FIELD = "__tc_related_case_count"

/** Other cases linking a grid row's source row, or `null` when unknown. */
export function getRelatedCaseCount(row: TableRowRead): number | null {
  const count = row[RELATED_CASE_COUNT_FIELD]
  return typeof count === "number" ? count : null
}

/**
 * Dims links whose source row is gone. They stay selectable so they can be
 * unlinked.
 */
export const UNAVAILABLE_ROW_CLASS_RULES: RowClassRules<TableRowRead> = {
  "opacity-50": (params) => params.data?.[UNAVAILABLE_ROW_FLAG] === true,
}

/**
 * Whether a grid row still has its source table row. A link whose row was
 * deleted has nothing to edit.
 */
export function isAvailableRow(row: TableRowRead): boolean {
  return row[UNAVAILABLE_ROW_FLAG] !== true
}

/** Flatten a case-row link into the grid row shape the table's columns expect. */
export function toGridRow(link: CaseTableRowRead): TableRowRead {
  const payload =
    link.row_data && typeof link.row_data === "object" ? link.row_data : {}
  return {
    created_at: link.created_at,
    updated_at: link.updated_at,
    ...payload,
    id: link.row_id,
    [UNAVAILABLE_ROW_FLAG]: link.is_row_available === false || !link.row_data,
    [RELATED_CASE_COUNT_FIELD]: link.related_case_count ?? null,
  }
}
