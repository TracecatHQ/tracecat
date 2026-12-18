"use client"

import { type ReactNode, useEffect, useRef } from "react"
import { useSessionChat } from "@/app/workspaces/[workspaceId]/sessions/layout"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { CenteredSpinner } from "@/components/loading/spinner"
import { SessionsHeader } from "@/components/sessions/sessions-header"
import { SessionsTable } from "@/components/sessions/sessions-table"
import { toast } from "@/components/ui/use-toast"
import { useBulkDeleteSelection } from "@/hooks/use-bulk-delete-selection"
import { type UseSessionsResult, useDeleteApproval } from "@/hooks/use-sessions"
import type {
  SessionColumnId,
  SessionFilters,
  SessionOrderBy,
} from "@/lib/sessions"

/** Count shown in the toolbar; more pages may exist beyond the loaded rows. */
function sessionCountLabel(count: number, hasMore: boolean): string {
  if (hasMore) {
    return `Showing ${count}`
  }
  return count === 1 ? "1 session" : `${count} sessions`
}

interface SessionsLayoutProps {
  list: UseSessionsResult
  filters: SessionFilters
  onFiltersChange: (patch: Partial<SessionFilters>) => void
  orderBy: SessionOrderBy
  sort: "asc" | "desc"
  onSortChange: (orderBy: SessionOrderBy, sort: "asc" | "desc") => void
  columns: SessionColumnId[]
  onToggleColumn: (column: SessionColumnId) => void
  caseId: string | null
  onClearCaseFilter: () => void
  viewMenu?: ReactNode
  viewPanel?: ReactNode
  viewActions?: ReactNode
}

/** The sessions page body: header controls over one flat list of sessions. */
export function SessionsLayout({
  list,
  filters,
  onFiltersChange,
  orderBy,
  sort,
  onSortChange,
  columns,
  onToggleColumn,
  caseId,
  onClearCaseFilter,
  viewMenu,
  viewPanel,
  viewActions,
}: SessionsLayoutProps) {
  const {
    sessions,
    selectedId,
    selectedSession,
    setSelectedId,
    isLoading,
    error,
  } = list
  const { setSelectedSession, setChatOpen, registerOnClose } = useSessionChat()
  const canDeleteApproval = useScopeCheck("agent:delete")
  const {
    mutateAsync: deleteApproval,
    variables,
    isPending: isDeletePending,
  } = useDeleteApproval()
  const deletingId = isDeletePending ? (variables ?? null) : null
  const bulk = useBulkDeleteSelection({
    noun: "approval",
    eligibleIds: canDeleteApproval
      ? sessions
          .filter((item) => item.statusGroup === "approval_required")
          .map((item) => item.id)
      : [],
    remove: async (id) => {
      await deleteApproval(id)
      if (selectedIdRef.current === id) setSelectedId(null)
    },
  })

  // Always reflects the current selectedId without closing over a stale value.
  const selectedIdRef = useRef(selectedId)
  useEffect(() => {
    selectedIdRef.current = selectedId
  }, [selectedId])

  // Register callback to clear selection when chat is closed from layout
  useEffect(() => {
    registerOnClose(() => setSelectedId(null))
  }, [registerOnClose, setSelectedId])

  useEffect(() => {
    setSelectedSession(selectedSession)
    setChatOpen(!!selectedSession)
  }, [selectedSession, setSelectedSession, setChatOpen])

  const handleDeleteItem = async (id: string) => {
    try {
      await deleteApproval(id)
      if (selectedIdRef.current === id) {
        setSelectedId(null)
      }
    } catch {
      toast({
        title: "Failed to delete approval",
        description: "Could not delete this approval. Please try again.",
        variant: "destructive",
      })
    }
  }

  let content: ReactNode
  if (isLoading) {
    content = (
      <div className="flex size-full items-center justify-center">
        <CenteredSpinner />
      </div>
    )
  } else if (error) {
    content = (
      <div className="flex size-full items-center justify-center">
        <span className="text-sm text-red-500">
          Failed to load sessions: {error.message}
        </span>
      </div>
    )
  } else {
    content = (
      <SessionsTable
        sessions={sessions}
        columns={columns}
        selectedId={selectedId}
        deletingId={deletingId ?? null}
        hasMore={list.hasMore}
        isLoadingMore={list.isLoadingMore}
        onLoadMore={list.loadMore}
        onSelect={setSelectedId}
        onDelete={canDeleteApproval ? handleDeleteItem : undefined}
        renderSelection={
          bulk.toolbar
            ? (session) => bulk.rowCheckbox(session.id, `session ${session.id}`)
            : undefined
        }
      />
    )
  }

  return (
    <div className="flex size-full flex-col">
      <SessionsHeader
        selection={bulk.toolbar}
        filters={filters}
        onFiltersChange={onFiltersChange}
        orderBy={orderBy}
        sort={sort}
        onSortChange={onSortChange}
        columns={columns}
        onToggleColumn={onToggleColumn}
        caseId={caseId}
        onClearCaseFilter={onClearCaseFilter}
        count={
          sessions.length > 0 ? (
            <span className="text-xs text-muted-foreground">
              {sessionCountLabel(sessions.length, list.hasMore)}
            </span>
          ) : null
        }
        viewMenu={viewMenu}
        viewPanel={viewPanel}
        viewActions={viewActions}
      />
      {bulk.dialog}
      <div className="min-h-0 flex-1">{content}</div>
    </div>
  )
}
