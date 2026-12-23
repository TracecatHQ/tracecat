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
import { useLocalStorage } from "@/hooks/use-local-storage"
import {
  type ActiveSavedView,
  type SavedViewLists,
  useActiveSavedView,
  useSavedViewControls,
  useSavedViews,
} from "@/hooks/use-saved-views"
import { useSessions } from "@/hooks/use-sessions"
import { useWorkspaceDetails } from "@/hooks/use-workspace"
import {
  DEFAULT_SESSION_FILTERS,
  DEFAULT_SESSION_SORT,
  getSessionsHrefWithoutCaseFilter,
  normalizeSessionColumns,
  parseSessionsCaseId,
  parseSessionsSessionId,
  SESSION_COLUMN_IDS,
  SESSIONS_SESSION_PARAM,
  type SessionColumnId,
  type SessionFilters,
  sessionStateToView,
  viewToSessionState,
} from "@/lib/sessions"
import { useWorkspaceId } from "@/providers/workspace-id"

export default function SessionsPage() {
  const canReadSessions = useScopeCheck("agent:read")
  const workspaceId = useWorkspaceId()
  const searchParams = useSearchParams()
  const hasDeepLinkFilter = Boolean(
    parseSessionsSessionId(searchParams?.get(SESSIONS_SESSION_PARAM) ?? null) ||
      parseSessionsCaseId(searchParams?.get("caseId") ?? null)
  )
  const { workspace, workspaceLoading } = useWorkspaceDetails({
    enabled: canReadSessions === true,
  })
  const lists = useSavedViews<AgentSessionViewRead>(
    "sessions",
    workspaceId,
    canReadSessions === true
  )
  const active = useActiveSavedView(lists, {
    defaultViewId: hasDeepLinkFilter
      ? null
      : (workspace?.settings?.default_session_view_id ?? null),
    isDefaultLoading: !hasDeepLinkFilter && workspaceLoading,
  })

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
  const caseId = parseSessionsCaseId(searchParams?.get("caseId") ?? null)
  const linkedSessionId = parseSessionsSessionId(
    searchParams?.get(SESSIONS_SESSION_PARAM) ?? null
  )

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
    caseId,
    initialSelectedId: linkedSessionId,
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
