"use client"

import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useCallback, useMemo, useState } from "react"
import type { AgentSessionViewQuery, AgentSessionViewRead } from "@/client"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { SessionsLayout } from "@/components/sessions"
import { hasSessionFilters } from "@/components/sessions/sessions-header"
import {
  SavedViewActions,
  SavedViewEditorPanel,
  SavedViewMenu,
  useSavedViewEditor,
} from "@/components/views/saved-view-switcher"
import { useEntitlements } from "@/hooks/use-entitlements"
import { useLocalStorage } from "@/hooks/use-local-storage"
import {
  type ActiveSavedView,
  type SavedViewLists,
  useActiveSavedView,
  useSavedViewControls,
  useSavedViews,
} from "@/hooks/use-saved-views"
import { useSessions } from "@/hooks/use-sessions"
import {
  DEFAULT_SESSION_FILTERS,
  DEFAULT_SESSION_SORT,
  getSessionsHrefWithoutCaseFilter,
  normalizeSessionColumns,
  parseSessionsCaseId,
  SESSION_COLUMN_IDS,
  type SessionColumnId,
  type SessionFilters,
  sessionStateToView,
  viewToSessionState,
} from "@/lib/sessions"
import { useWorkspaceId } from "@/providers/workspace-id"

export default function SessionsPage() {
  const canReadSessions = useScopeCheck("agent:read")
  const workspaceId = useWorkspaceId()
  const lists = useSavedViews<AgentSessionViewRead>(
    "sessions",
    workspaceId,
    canReadSessions === true
  )
  const active = useActiveSavedView(lists)

  if (!canReadSessions) {
    return null
  }
  // Wait for the view named in the URL, so the list never flashes unfiltered.
  if (active.isLoading) {
    return null
  }
  // Mount the list once per view, with the view's filters as its start state.
  return (
    <SessionsList
      key={active.view?.id ?? "all"}
      workspaceId={workspaceId}
      lists={lists}
      active={active}
    />
  )
}

function SessionsList({
  workspaceId,
  lists,
  active,
}: {
  workspaceId: string
  lists: SavedViewLists<AgentSessionViewRead>
  active: ActiveSavedView<AgentSessionViewRead>
}) {
  const pathname = usePathname()
  const router = useRouter()
  const searchParams = useSearchParams()
  const { hasEntitlement, isLoading: entitlementsLoading } = useEntitlements()
  const requestedCaseId = parseSessionsCaseId(
    searchParams?.get("caseId") ?? null
  )
  // Case-filtered sessions require case add-ons; ignore the param otherwise.
  const caseId =
    requestedCaseId && hasEntitlement("case_addons") ? requestedCaseId : null

  const { view } = active
  const initial = useMemo(
    () => (view ? viewToSessionState(view) : null),
    [view]
  )
  const [filters, setFilters] = useState<SessionFilters>(
    initial?.filters ?? DEFAULT_SESSION_FILTERS
  )
  const [orderBy, setOrderBy] = useState(
    initial?.orderBy ?? DEFAULT_SESSION_SORT.orderBy
  )
  const [sort, setSort] = useState(initial?.sort ?? DEFAULT_SESSION_SORT.sort)

  // A view keeps its own columns; without one, the choice is the user's own.
  const [personalColumns, setPersonalColumns] = useLocalStorage<string[]>(
    "sessions-columns",
    SESSION_COLUMN_IDS
  )
  const [viewColumns, setViewColumns] = useState<SessionColumnId[] | null>(
    view?.columns ? (initial?.columns ?? null) : null
  )
  const columns = viewColumns ?? normalizeSessionColumns(personalColumns)
  const toggleColumn = (column: SessionColumnId) => {
    const next = columns.includes(column)
      ? columns.filter((id) => id !== column)
      : normalizeSessionColumns([...columns, column])
    if (view) {
      setViewColumns(next)
    } else {
      setPersonalColumns(next)
    }
  }

  const list = useSessions({
    filters,
    orderBy,
    sort,
    enabled: requestedCaseId === null || !entitlementsLoading,
    caseId,
  })

  const patchFilters = useCallback(
    (patch: Partial<SessionFilters>) =>
      setFilters((previous) => ({ ...previous, ...patch })),
    []
  )
  const clearCaseFilter = () => {
    router.replace(
      getSessionsHrefWithoutCaseFilter(pathname, searchParams?.toString() ?? "")
    )
  }

  const current = useMemo(
    () => sessionStateToView(filters, orderBy, sort, columns),
    [filters, orderBy, sort, columns]
  )
  const saved = useMemo(
    () =>
      initial
        ? sessionStateToView(
            initial.filters,
            initial.orderBy,
            initial.sort,
            view?.columns ? initial.columns : columns
          )
        : null,
    [initial, view, columns]
  )
  const reset = useCallback(() => {
    setFilters(initial?.filters ?? DEFAULT_SESSION_FILTERS)
    setOrderBy(initial?.orderBy ?? DEFAULT_SESSION_SORT.orderBy)
    setSort(initial?.sort ?? DEFAULT_SESSION_SORT.sort)
    setViewColumns(view?.columns ? (initial?.columns ?? null) : null)
  }, [initial, view])
  const controls = useSavedViewControls<
    AgentSessionViewQuery,
    AgentSessionViewRead
  >({
    resource: "sessions",
    workspaceId,
    lists,
    active,
    current,
    saved,
    onReset: reset,
  })
  const editor = useSavedViewEditor()

  return (
    <SessionsLayout
      list={list}
      filters={filters}
      onFiltersChange={patchFilters}
      orderBy={orderBy}
      sort={sort}
      onSortChange={(nextOrderBy, nextSort) => {
        setOrderBy(nextOrderBy)
        setSort(nextSort)
      }}
      columns={columns}
      onToggleColumn={toggleColumn}
      caseId={caseId}
      onClearCaseFilter={clearCaseFilter}
      viewMenu={
        <SavedViewMenu
          resource="sessions"
          workspaceId={workspaceId}
          controls={controls}
          editor={editor}
        />
      }
      viewPanel={
        editor.mode && (
          <SavedViewEditorPanel
            key={
              editor.mode.kind === "create"
                ? "create"
                : `${editor.mode.kind}-${editor.mode.view.id}`
            }
            resource="sessions"
            workspaceId={workspaceId}
            controls={controls}
            editor={editor}
            mode={editor.mode}
          />
        )
      }
      viewActions={
        <SavedViewActions
          controls={controls}
          editor={editor}
          hasFilters={hasSessionFilters(filters)}
          clearFilters={() => setFilters(DEFAULT_SESSION_FILTERS)}
        />
      }
    />
  )
}
