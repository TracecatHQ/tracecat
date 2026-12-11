/**
 * Utilities for the sessions list.
 */

import type {
  AgentSessionEntity,
  AgentSessionItemStatus,
  AgentSessionStatusGroup,
  AgentSessionViewQuery,
  AgentSessionViewRead,
  RelativeTimeFilter,
} from "@/client"
import type { SavedViewPayload } from "@/hooks/use-saved-views"
import {
  type CaseDateFilterValue,
  DEFAULT_DATE_FILTER,
  toEndOfDay,
} from "@/lib/case-query"

const UUID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i

/** Return a valid UUID from Sessions URL state, or nothing. */
function parseSessionsUuid(value: string | null): string | null {
  if (!value) {
    return null
  }
  const id = value.trim()
  return UUID_PATTERN.test(id) ? id : null
}

/** Return a valid case UUID from Sessions URL state, or no filter. */
export function parseSessionsCaseId(value: string | null): string | null {
  return parseSessionsUuid(value)
}

/** URL parameter of the Sessions page that opens one session. */
export const SESSIONS_SESSION_PARAM = "session"

/** Return the session the Sessions URL opens, or none. */
export function parseSessionsSessionId(value: string | null): string | null {
  return parseSessionsUuid(value)
}

/** Remove only the case filter from a Sessions URL, preserving other state. */
export function getSessionsHrefWithoutCaseFilter(
  pathname: string,
  query: string
): string {
  const params = new URLSearchParams(query)
  params.delete("caseId")
  const nextQuery = params.toString()
  return nextQuery ? `${pathname}?${nextQuery}` : pathname
}

/**
 * Get display color class for status badge.
 */
export function getStatusBadgeClass(status: AgentSessionItemStatus): string {
  switch (status) {
    case "pending":
      return "border-amber-500/50 text-amber-600"
    case "completed":
      return "border-emerald-500/50 text-emerald-600"
    case "failed":
      return "border-red-500/50 text-red-600"
    default:
      return ""
  }
}

/** Columns the session search API can order by. */
export type SessionOrderBy = "created_at" | "updated_at"

/** The filters applied to the sessions list. */
export interface SessionFilters {
  searchQuery: string
  /** Display statuses to keep; empty keeps all. */
  statuses: AgentSessionStatusGroup[]
  entityType: AgentSessionEntity | "all"
  /** A user ID, or "me" for the signed-in user. */
  createdBy: string | null
  agentPresetId: string | null
  updatedAfter: CaseDateFilterValue
  createdAfter: CaseDateFilterValue
}

/** No filters: every session the user can see. */
export const DEFAULT_SESSION_FILTERS: SessionFilters = {
  searchQuery: "",
  statuses: [],
  entityType: "all",
  createdBy: null,
  agentPresetId: null,
  updatedAfter: DEFAULT_DATE_FILTER,
  createdAfter: DEFAULT_DATE_FILTER,
}

/** Default order of the sessions list: most recently updated first. */
export const DEFAULT_SESSION_SORT: {
  orderBy: SessionOrderBy
  sort: "asc" | "desc"
} = { orderBy: "updated_at", sort: "desc" }

const DAY_MS = 24 * 60 * 60 * 1000

const PRESET_DAYS = { "1d": 1, "3d": 3, "1w": 7, "1m": 30 } as const

/**
 * Resolve a date filter to absolute ISO bounds, relative to now.
 *
 * The result depends on the current time. Pin it once per selection, for
 * example in a `useMemo` keyed on the filter, and never call it per fetch.
 */
export function resolveSessionDateFilter(filter: CaseDateFilterValue): {
  after: string | null
  before: string | null
} {
  if (filter.type === "preset") {
    if (filter.value === null) return { after: null, before: null }
    const cutoff = Date.now() - PRESET_DAYS[filter.value] * DAY_MS
    return { after: new Date(cutoff).toISOString(), before: null }
  }
  return {
    after: filter.value.from?.toISOString() ?? null,
    before: filter.value.to
      ? toUpperBound(filter.value.to).toISOString()
      : null,
  }
}

/**
 * Upper bound for a range end. The date picker yields local midnight, which
 * means the whole day; an end with a time of day is kept exact.
 */
function toUpperBound(date: Date): Date {
  const isMidnight =
    date.getHours() === 0 &&
    date.getMinutes() === 0 &&
    date.getSeconds() === 0 &&
    date.getMilliseconds() === 0
  return isMidnight ? toEndOfDay(date) : date
}

/** Optional columns of the sessions list. The title always shows. */
export type SessionColumnId =
  | "source"
  | "workflow"
  | "created_by"
  | "created_at"
  | "updated_at"

/** Every optional sessions column, in display order. */
export const SESSION_COLUMN_IDS: SessionColumnId[] = [
  "source",
  "workflow",
  "created_by",
  "created_at",
  "updated_at",
]

const DATE_PRESETS = new Set(["1d", "3d", "1w", "1m"])

/** Convert a date filter chip's value to the window a view stores. */
export function dateFilterToView(
  filter: CaseDateFilterValue
): RelativeTimeFilter | null {
  if (filter.type === "preset") {
    return filter.value ? { preset: filter.value } : null
  }
  if (!filter.value.from && !filter.value.to) return null
  return {
    start: filter.value.from?.toISOString() ?? null,
    end: filter.value.to ? toUpperBound(filter.value.to).toISOString() : null,
  }
}

/** Convert a view's stored time window to a date filter chip's value. */
export function viewToDateFilter(
  filter: RelativeTimeFilter | null | undefined
): CaseDateFilterValue {
  if (filter?.preset && DATE_PRESETS.has(filter.preset)) {
    return {
      type: "preset",
      value: filter.preset as "1d" | "3d" | "1w" | "1m",
    }
  }
  if (filter?.start || filter?.end) {
    return {
      type: "range",
      value: {
        from: filter.start ? new Date(filter.start) : undefined,
        to: filter.end ? new Date(filter.end) : undefined,
      },
    }
  }
  return DEFAULT_DATE_FILTER
}

/** What the sessions list shows, in the shape a session view stores. */
export function sessionStateToView(
  filters: SessionFilters,
  orderBy: SessionOrderBy,
  sort: "asc" | "desc",
  columns: SessionColumnId[]
): SavedViewPayload<AgentSessionViewQuery> {
  return {
    query: {
      search: filters.searchQuery.trim() || null,
      status: filters.statuses.length > 0 ? filters.statuses : null,
      entity_type: filters.entityType === "all" ? null : filters.entityType,
      created_by: filters.createdBy,
      agent_preset_id: filters.agentPresetId,
      updated: dateFilterToView(filters.updatedAfter),
      created: dateFilterToView(filters.createdAfter),
    },
    order_by: orderBy,
    sort,
    columns,
  }
}

/** Keep only known session columns, in display order. */
export function normalizeSessionColumns(
  columns: readonly string[] | null | undefined
): SessionColumnId[] {
  if (!columns) return SESSION_COLUMN_IDS
  return SESSION_COLUMN_IDS.filter((column) => columns.includes(column))
}

/** The list state a session view opens with. */
export function viewToSessionState(view: AgentSessionViewRead): {
  filters: SessionFilters
  orderBy: SessionOrderBy
  sort: "asc" | "desc"
  columns: SessionColumnId[]
} {
  const { query } = view
  return {
    filters: {
      searchQuery: query.search ?? "",
      statuses: query.status ?? [],
      entityType: query.entity_type ?? "all",
      createdBy: query.created_by ?? null,
      agentPresetId: query.agent_preset_id ?? null,
      updatedAfter: viewToDateFilter(query.updated),
      createdAfter: viewToDateFilter(query.created),
    },
    orderBy: view.order_by ?? DEFAULT_SESSION_SORT.orderBy,
    sort: view.sort ?? DEFAULT_SESSION_SORT.sort,
    columns: normalizeSessionColumns(view.columns),
  }
}
