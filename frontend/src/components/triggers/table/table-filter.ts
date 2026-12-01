import type {
  Filter_Input,
  Filter_Output,
  FilterOp,
  SqlType,
  TableColumnRead,
} from "@/client"

/**
 * The table filter builder's model and its mapping to and from the API's
 * filter tree (`tracecat.query.filters`). The builder edits one flat group:
 * conditions joined by "all" (`and`) or "any" (`or`). "Is not empty" is the
 * API's `{"not": {field, op: "is_null"}}`. Any other tree (nested groups,
 * other `not`s) can still be shown with `describeFilter` but not edited here.
 */

/** An operation the builder offers: the API's, plus "is not empty". */
export type DraftOp = FilterOp | "is_not_null"

/** How the builder's conditions combine. */
export type FilterMatch = "and" | "or"

/** One condition row of the builder. */
export interface ConditionDraft {
  /** A stable React key. */
  key: string
  /** A column name, or a deleted column's ID from a stored filter. */
  field: string
  op: DraftOp
  /** The value of a one-value operation, as typed. */
  value: string
  /** The values of `in` and `not_in`, as typed. */
  values: string[]
  /**
   * A stored filter's values by the text the builder shows for them. A value
   * left as it was is sent back exactly as stored, not re-read from text
   * (which would drop a timestamp's fractions of a second).
   */
  stored?: Map<string, AnyScalar>
  /**
   * A stored `in`/`not_in` list, sent back as it was while `values` still
   * shows it unchanged (an empty list included).
   */
  storedList?: AnyScalar[]
}

/** The builder's state. */
export interface FilterDraft {
  match: FilterMatch
  conditions: ConditionDraft[]
}

/** A column the filter can name. */
export interface FilterColumn {
  name: string
  type: SqlType
  /** The choices of a `SELECT` column. */
  options?: string[] | null
}

/** Value families, as the API groups column types for filters. */
type FieldFamily = "text" | "number" | "boolean" | "date" | "datetime" | "enum"

/** The system columns every table can filter on. */
export const SYSTEM_FILTER_COLUMNS: FilterColumn[] = [
  { name: "created_at", type: "TIMESTAMPTZ" },
  { name: "updated_at", type: "TIMESTAMPTZ" },
]

/**
 * The operations the API allows per value family. Mirrors the `*_OPS` sets
 * in `tracecat/tables/query.py`; "is not empty" is offered wherever "is
 * empty" is.
 */
const OPS_BY_FAMILY: Record<FieldFamily, readonly DraftOp[]> = {
  text: [
    "eq",
    "ne",
    "contains",
    "starts_with",
    "in",
    "not_in",
    "is_null",
    "is_not_null",
  ],
  number: [
    "eq",
    "ne",
    "gt",
    "gte",
    "lt",
    "lte",
    "in",
    "not_in",
    "is_null",
    "is_not_null",
  ],
  boolean: ["eq", "ne", "is_null", "is_not_null"],
  date: ["eq", "ne", "gt", "gte", "lt", "lte", "is_null", "is_not_null"],
  datetime: ["eq", "ne", "gt", "gte", "lt", "lte", "is_null", "is_not_null"],
  enum: ["eq", "ne", "in", "not_in", "is_null", "is_not_null"],
}

const COMPARISON_LABELS: Partial<Record<DraftOp, string>> = {
  gt: "is greater than",
  gte: "is at least",
  lt: "is less than",
  lte: "is at most",
}

const TEMPORAL_LABELS: Partial<Record<DraftOp, string>> = {
  gt: "is after",
  gte: "is on or after",
  lt: "is before",
  lte: "is on or before",
}

const OP_LABELS: Record<DraftOp, string> = {
  eq: "is",
  ne: "is not",
  in: "is any of",
  not_in: "is none of",
  gt: "is greater than",
  gte: "is at least",
  lt: "is less than",
  lte: "is at most",
  contains: "contains",
  starts_with: "starts with",
  is_null: "is empty",
  is_not_null: "is not empty",
}

// Short forms for the read-only summary, which doesn't know column types.
const SUMMARY_OPS: Partial<Record<DraftOp, string>> = {
  gt: ">",
  gte: "≥",
  lt: "<",
  lte: "≤",
}

function familyOf(type: SqlType): FieldFamily | null {
  switch (type) {
    case "TEXT":
      return "text"
    case "INTEGER":
    case "NUMERIC":
      return "number"
    case "BOOLEAN":
      return "boolean"
    case "DATE":
      return "date"
    case "TIMESTAMPTZ":
      return "datetime"
    case "SELECT":
      return "enum"
    default:
      // JSONB and MULTI_SELECT can't be filtered on.
      return null
  }
}

/**
 * The columns of a table the filter can name: user columns of a filterable
 * type, then `created_at` and `updated_at`.
 */
export function filterableColumns(columns: TableColumnRead[]): FilterColumn[] {
  const user = columns
    .filter((column) => familyOf(column.type) !== null)
    .map(({ name, type, options }) => ({ name, type, options }))
  return [...user, ...SYSTEM_FILTER_COLUMNS]
}

/** The operations a column offers, in menu order. */
export function opsFor(column: FilterColumn): readonly DraftOp[] {
  const family = familyOf(column.type)
  return family ? OPS_BY_FAMILY[family] : []
}

/** The builder's label for an operation on a column. */
export function opLabel(op: DraftOp, column: FilterColumn | undefined): string {
  const family = column ? familyOf(column.type) : null
  if (family === "date" || family === "datetime") {
    return TEMPORAL_LABELS[op] ?? OP_LABELS[op]
  }
  if (family === "number") {
    return COMPARISON_LABELS[op] ?? OP_LABELS[op]
  }
  return OP_LABELS[op]
}

/** Whether an operation takes no value. */
export function isValueless(op: DraftOp): boolean {
  return op === "is_null" || op === "is_not_null"
}

/** Whether an operation takes a list of values. */
export function isListOp(op: DraftOp): boolean {
  return op === "in" || op === "not_in"
}

let nextKey = 0

/** A new, empty condition row. */
export function emptyCondition(): ConditionDraft {
  nextKey += 1
  return {
    key: `condition-${nextKey}`,
    field: "",
    op: "eq",
    value: "",
    values: [],
  }
}

/** An empty builder: no conditions, so every row matches. */
export function emptyDraft(): FilterDraft {
  return { match: "and", conditions: [] }
}

type AnyFilter = Filter_Input | Filter_Output
type AnyScalar = string | number | boolean

function isCondition(
  node: AnyFilter
): node is Extract<AnyFilter, { field: string }> {
  return "field" in node
}

function toText(value: unknown): string {
  if (value === null || value === undefined) {
    return ""
  }
  return String(value)
}

function rowFromNode(node: AnyFilter): ConditionDraft | null {
  if ("not" in node) {
    const inner = node.not
    if (isCondition(inner) && inner.op === "is_null") {
      return { ...emptyCondition(), field: inner.field, op: "is_not_null" }
    }
    return null
  }
  if (!isCondition(node)) {
    return null
  }
  const scalars = Array.isArray(node.value) ? node.value : [node.value]
  // The value inputs are one line each (and list entries one per line), so a
  // text value with a line break can't survive an edit: keep such a filter
  // as stored. Browsers turn "\r" and "\r\n" into "\n" in a textarea too.
  if (
    scalars.some((value) => typeof value === "string" && /[\r\n]/.test(value))
  ) {
    return null
  }
  const stored = new Map<string, AnyScalar>()
  for (const scalar of scalars) {
    if (scalar !== null && scalar !== undefined) {
      stored.set(toText(scalar), scalar)
    }
  }
  const row = { ...emptyCondition(), field: node.field, op: node.op, stored }
  if (Array.isArray(node.value)) {
    // An empty line is dropped from a text list, so an empty value can't
    // survive an edit either.
    // Values are matched back to the stored ones by their text, so two that
    // read the same (such as 1 and "1") can't be told apart either.
    const texts = node.value.map(toText)
    if (
      node.value.some((value) => value === "") ||
      new Set(texts).size !== texts.length
    ) {
      return null
    }
    return { ...row, values: node.value.map(toText), storedList: node.value }
  }
  return { ...row, value: toText(node.value) }
}

/** Whether a list condition still shows its stored list unchanged. */
function isStoredList(condition: ConditionDraft): boolean {
  const stored = condition.storedList
  return (
    stored !== undefined &&
    stored.length === condition.values.length &&
    stored.every((value, index) => toText(value) === condition.values[index])
  )
}

/**
 * The values of a list condition: one per entry, empty lines of a text list
 * left out. Text keeps its spaces.
 */
function listValues(condition: ConditionDraft): string[] {
  return condition.values.filter((value) => value !== "")
}

/**
 * The builder state for a stored filter, or `null` when the builder can't
 * edit its shape (nested groups, a `not` other than "is not empty", a text
 * value with a line break, or a list value that is empty or reads like
 * another).
 */
export function draftFromFilter(
  filter: AnyFilter | null | undefined
): FilterDraft | null {
  if (!filter) {
    return emptyDraft()
  }
  let match: FilterMatch = "and"
  let children: AnyFilter[] = [filter]
  if ("and" in filter) {
    children = filter.and
  } else if ("or" in filter) {
    match = "or"
    children = filter.or
  }
  const conditions: ConditionDraft[] = []
  for (const child of children) {
    const row = rowFromNode(child)
    if (row === null) {
      return null
    }
    conditions.push(row)
  }
  return { match, conditions }
}

const DATE_TIME = /^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)$/

/**
 * A stored date-time in a form the browser reads as the API does. The API
 * takes `T`, `t` or a space between date and time, and reads a value without
 * an offset as UTC; the browser would read it as local time. Anything else
 * comes back as it is.
 */
export function asUtcTimestamp(value: string): string {
  const match = DATE_TIME.exec(value)
  return match ? `${match[1]}T${match[2]}Z` : value
}

/**
 * A `datetime-local` input's value for a stored timestamp, in local time to
 * the second.
 * Text that isn't a timestamp comes back as it is.
 */
export function toLocalDateTime(value: string): string {
  const date = new Date(asUtcTimestamp(value))
  if (value === "" || Number.isNaN(date.getTime())) {
    return value
  }
  const pad = (n: number) => String(n).padStart(2, "0")
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
}

/**
 * A stored filter's builder state with timestamps in the form the
 * `datetime-local` input shows: local time, to the second.
 */
export function localizeDraft(
  draft: FilterDraft,
  columns: FilterColumn[]
): FilterDraft {
  return {
    ...draft,
    conditions: draft.conditions.map((condition) => {
      const column = columns.find((each) => each.name === condition.field)
      if (column?.type !== "TIMESTAMPTZ" || isListOp(condition.op)) {
        return condition
      }
      const stored = new Map(
        [...(condition.stored ?? [])].map(([text, scalar]) => [
          toLocalDateTime(text),
          scalar,
        ])
      )
      return {
        ...condition,
        value: toLocalDateTime(condition.value),
        stored,
      }
    }),
  }
}

/**
 * One typed value as the API takes it. Text the column's type can't read is
 * sent as typed, so the API's validation error names the condition.
 */
function apiScalar(column: FilterColumn | undefined, text: string): AnyScalar {
  const family = column ? familyOf(column.type) : "text"
  switch (family) {
    case "number": {
      // Only when JSON holds it exactly: a bigint or a long decimal goes as
      // text, which the API reads as an exact decimal.
      const number = Number(text)
      const exact =
        String(number) === text.trim() &&
        (!Number.isInteger(number) || Number.isSafeInteger(number))
      return exact ? number : text
    }
    case "boolean":
      return text === "true"
    case "datetime": {
      // A `datetime-local` value is local time; the API compares instants.
      const date = new Date(text)
      return Number.isNaN(date.getTime()) ? text : date.toISOString()
    }
    default:
      return text
  }
}

/**
 * Whether a stored value has a type the column takes now. A column's type
 * can change after the filter was stored; a stored number must not go to a
 * text column. A number column takes numbers and numeric text.
 */
function fitsColumn(
  value: AnyScalar,
  column: FilterColumn | undefined
): boolean {
  switch (column ? familyOf(column.type) : "text") {
    case "number":
      return typeof value === "number" || typeof value === "string"
    case "boolean":
      return typeof value === "boolean"
    default:
      return typeof value === "string"
  }
}

/**
 * The value to send for typed text: the stored value it shows, if it fits
 * the column, so an untouched value goes back exactly (and a stored integer
 * the browser rounded still reaches `hasInexactNumber`); else the text read
 * for the column's type.
 */
function valueFor(
  condition: ConditionDraft,
  column: FilterColumn | undefined,
  text: string
): AnyScalar {
  const stored = condition.stored?.get(text)
  // A stored integer the browser already rounded goes back as the number
  // whatever the column now is, so `hasInexactNumber` refuses the save
  // instead of the rounded text going out.
  const rounded =
    typeof stored === "number" &&
    Number.isInteger(stored) &&
    !Number.isSafeInteger(stored)
  return stored !== undefined && (rounded || fitsColumn(stored, column))
    ? stored
    : apiScalar(column, text)
}

/** Whether a list condition can go back as its stored list, unchanged. */
function keepsStoredList(
  condition: ConditionDraft,
  column: FilterColumn | undefined
): boolean {
  return (
    isStoredList(condition) &&
    (condition.storedList ?? []).every((value) => fitsColumn(value, column))
  )
}

/** Problems the form catches before asking the API, by condition key. */
export type ConditionErrors = Record<string, string>

/**
 * Check every condition can be sent: a known column, an operation it
 * allows, and its values.
 */
export function validateDraft(
  draft: FilterDraft,
  columns: FilterColumn[]
): ConditionErrors {
  const errors: ConditionErrors = {}
  for (const condition of draft.conditions) {
    const column = columns.find((each) => each.name === condition.field)
    if (!condition.field) {
      errors[condition.key] = "Pick a column."
    } else if (!column) {
      errors[condition.key] =
        "This column no longer exists. Pick another column or remove this condition."
    } else if (!opsFor(column).includes(condition.op)) {
      errors[condition.key] = "Pick an operation."
    } else if (isListOp(condition.op)) {
      if (!isStoredList(condition) && listValues(condition).length === 0) {
        errors[condition.key] = "Add at least one value."
      }
    } else if (
      !isValueless(condition.op) &&
      condition.value.trim() === "" &&
      // A text column can hold "" or spaces, so a stored one is kept.
      !(column.type === "TEXT" && condition.stored?.has(condition.value))
    ) {
      errors[condition.key] = "Enter a value."
    }
  }
  return errors
}

/**
 * The API filter for the builder's state, or `null` (every row) with no
 * conditions. Call `validateDraft` first.
 */
export function filterFromDraft(
  draft: FilterDraft,
  columns: FilterColumn[]
): Filter_Input | null {
  const nodes = draft.conditions.map((condition): Filter_Input => {
    const column = columns.find((each) => each.name === condition.field)
    if (condition.op === "is_not_null") {
      return { not: { field: condition.field, op: "is_null" } }
    }
    if (condition.op === "is_null") {
      return { field: condition.field, op: "is_null" }
    }
    if (isListOp(condition.op)) {
      return {
        field: condition.field,
        op: condition.op,
        value: keepsStoredList(condition, column)
          ? (condition.storedList ?? [])
          : listValues(condition).map((value) =>
              valueFor(condition, column, value)
            ),
      }
    }
    return {
      field: condition.field,
      op: condition.op,
      value: valueFor(condition, column, condition.value),
    }
  })
  if (nodes.length === 0) {
    return null
  }
  if (nodes.length === 1) {
    return nodes[0]
  }
  return draft.match === "and" ? { and: nodes } : { or: nodes }
}

/**
 * Whether a filter holds an integer the browser can't hold exactly. Typed
 * numbers that large are sent as text, so one here came from a stored filter
 * and was already rounded when the browser read it.
 */
export function hasInexactNumber(filter: AnyFilter | null): boolean {
  if (filter === null) {
    return false
  }
  if ("and" in filter) {
    return filter.and.some(hasInexactNumber)
  }
  if ("or" in filter) {
    return filter.or.some(hasInexactNumber)
  }
  if ("not" in filter) {
    return hasInexactNumber(filter.not)
  }
  const values = Array.isArray(filter.value) ? filter.value : [filter.value]
  return values.some(
    (value) =>
      typeof value === "number" &&
      Number.isInteger(value) &&
      !Number.isSafeInteger(value)
  )
}

const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

/** Whether a stored filter's field is a deleted column's ID. */
export function isDeletedColumnField(field: string): boolean {
  return UUID_PATTERN.test(field)
}

function describeValue(value: unknown): string {
  if (typeof value === "string") {
    return `"${value}"`
  }
  return toText(value)
}

function describeNode(node: AnyFilter, nested: boolean): string {
  if ("and" in node || "or" in node) {
    const [joiner, children] =
      "and" in node ? [" and ", node.and] : [" or ", node.or]
    const text = children.map((child) => describeNode(child, true)).join(joiner)
    return nested && children.length > 1 ? `(${text})` : text
  }
  if ("not" in node) {
    const inner = node.not
    if (isCondition(inner) && inner.op === "is_null") {
      return `${describeField(inner.field)} is not empty`
    }
    return `not ${describeNode(inner, true)}`
  }
  const field = describeField(node.field)
  if (node.op === "is_null") {
    return `${field} is empty`
  }
  const op = SUMMARY_OPS[node.op] ?? OP_LABELS[node.op]
  const value = Array.isArray(node.value)
    ? node.value.map(describeValue).join(", ")
    : describeValue(node.value)
  return `${field} ${op} ${value}`
}

function describeField(field: string): string {
  return isDeletedColumnField(field) ? "(deleted column)" : field
}

/** A stored filter in words, such as `severity is "high" and score ≥ 50`. */
export function describeFilter(filter: AnyFilter): string {
  return describeNode(filter, false)
}

const CONDITION_ERROR =
  /^Invalid filter condition for field (['"])(.*?)\1 with operation/

/**
 * The column an API validation error is about, from the filter compiler's
 * "Invalid filter condition for field 'x' with operation 'y': ..." message.
 */
export function fieldOfApiError(message: string): string | null {
  const match = CONDITION_ERROR.exec(message)
  return match ? match[2] : null
}
