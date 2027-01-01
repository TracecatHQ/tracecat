"use client"

import { TimerOffIcon } from "lucide-react"
import { useRouter } from "next/navigation"
import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import type {
  CaseBatchResponse,
  CaseDropdownDefinitionRead,
  CaseDurationDefinitionRead,
  CaseFieldReadMinimal,
  CaseListLayout,
  CasePriority,
  CaseReadMinimal,
  CaseSearchAggregateRead,
  CaseSeverity,
  CaseStatus,
  CasesSearchCasesData,
  CaseTagRead,
  CaseUpdate,
  CaseVerdict,
  WorkspaceAssignee,
} from "@/client"
import { CaseItem } from "@/components/cases/case-item"
import { useCaseSelection } from "@/components/cases/case-selection-context"
import { CaseSidePanel } from "@/components/cases/case-side-panel"
import {
  type CaseSortValue,
  DEFAULT_CASE_SORT,
} from "@/components/cases/case-sort"
import {
  CasesAccordion,
  orderCasesForDisplay,
  type StatusGroup,
} from "@/components/cases/cases-accordion"
import { CasesHeader, type CasesViewBar } from "@/components/cases/cases-header"
import { CasesTable } from "@/components/cases/cases-table"
import { DeleteCaseAlertDialog } from "@/components/cases/delete-case-dialog"
import type {
  FilterMode,
  SortDirection,
} from "@/components/filters/filter-multi-select"
import { CenteredSpinner } from "@/components/loading/spinner"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { useToast } from "@/components/ui/use-toast"
import type { StatusGroupQueryState } from "@/hooks/use-cases"
import type {
  CaseDateFilterValue,
  CaseTimeOfDayFilter,
  UseCasesFilters,
} from "@/lib/case-query"
import { runChunkedCaseBatch } from "@/lib/cases/batch"
import { caseClosureMessage } from "@/lib/cases/closure-message"
import { invalidateCaseListAndDetails } from "@/lib/cases/invalidation"
import { caseHref } from "@/lib/cases/urls"
import { getApiErrorDetail, isQueryTimeoutError } from "@/lib/errors"
import {
  useBatchChangeCaseParent,
  useBatchDeleteCases,
  useBatchUpdateCases,
} from "@/lib/hooks"
import { useQueryClient } from "@/lib/query"
import { useWorkspaceId } from "@/providers/workspace-id"

interface CasesLayoutProps {
  cases: CaseReadMinimal[]
  isLoading: boolean
  error: Error | null
  filters: UseCasesFilters
  appliedSearchQuery: string
  effectiveHierarchy: NonNullable<CasesSearchCasesData["hierarchy"]>
  isSearchPending: boolean
  /** Active assignable users for new case assignments (row menus). */
  members?: WorkspaceAssignee[]
  /** Known users for assignee filters (includes deactivated workspace members). */
  filterMembers?: WorkspaceAssignee[]
  tags?: CaseTagRead[]
  onSearchModeChange?: (mode: "full_text" | "literal") => void
  onSearchChange: (query: string) => void
  onSortByChange: (value: CaseSortValue) => void
  onStatusChange: (status: CaseStatus[]) => void
  onStatusModeChange: (mode: FilterMode) => void
  onPriorityChange: (priority: CasePriority[]) => void
  onPriorityModeChange: (mode: FilterMode) => void
  onPrioritySortDirectionChange: (direction: SortDirection) => void
  onSeverityChange: (severity: CaseSeverity[]) => void
  onSeverityModeChange: (mode: FilterMode) => void
  onSeveritySortDirectionChange: (direction: SortDirection) => void
  onVerdictChange: (verdict: CaseVerdict[]) => void
  /** Verdicts the triage settings mark as needing review, once loaded. */
  needsReviewVerdicts?: readonly CaseVerdict[]
  onAssigneeChange: (assignee: string[]) => void
  onAssigneeModeChange: (mode: FilterMode) => void
  onAssigneeSortDirectionChange: (direction: SortDirection) => void
  onTagChange: (tags: string[]) => void
  onTagModeChange: (mode: FilterMode) => void
  onTagSortDirectionChange: (direction: SortDirection) => void
  onUpdatedAfterChange: (value: CaseDateFilterValue) => void
  onCreatedAfterChange: (value: CaseDateFilterValue) => void
  onCreatedTimeOfDayChange?: (value: CaseTimeOfDayFilter | null) => void
  onIncludeSubCasesChange?: (value: boolean) => void
  dropdownDefinitions?: CaseDropdownDefinitionRead[]
  fieldDefinitions?: CaseFieldReadMinimal[]
  durationDefinitions?: CaseDurationDefinitionRead[]
  visibleColumnIds?: string[]
  onToggleColumn?: (columnId: string) => void
  /** "columns" shows one flat table with headers instead of status groups. */
  layout?: CaseListLayout
  onLayoutChange?: (layout: CaseListLayout) => void
  onDropdownFilterChange: (ref: string, values: string[]) => void
  onDropdownModeChange: (ref: string, mode: FilterMode) => void
  onDropdownSortDirectionChange: (ref: string, direction: SortDirection) => void
  totalFilteredCaseEstimate: number | null
  /** The total is the server's count cap; more cases match. */
  isCountCapped?: boolean
  stageCounts: CaseSearchAggregateRead["status_groups"] | null
  isCountsLoading: boolean
  isCountsFetching: boolean
  isCountsError?: boolean
  hasNextPage: boolean
  isFetchingNextPage: boolean
  onLoadMore: () => void
  /** Per-status-group paginated query state for accordion mode. */
  statusGroupQueries?: Partial<Record<StatusGroup, StatusGroupQueryState>>
  /** Controlled expanded status groups for accordion mode. */
  expandedStatusGroups?: StatusGroup[]
  onExpandedStatusGroupsChange?: (groups: StatusGroup[]) => void
  /** Saved-view controls for the header. */
  viewBar?: CasesViewBar
}

/** Workspace case list with a promoted exact match and filtered results. */
export function CasesLayout({
  cases,
  isLoading,
  error,
  filters,
  appliedSearchQuery,
  effectiveHierarchy,
  isSearchPending,
  members,
  filterMembers,
  tags,
  onSearchModeChange,
  onSearchChange,
  onSortByChange,
  onStatusChange,
  onStatusModeChange,
  onPriorityChange,
  onPriorityModeChange,
  onPrioritySortDirectionChange,
  onSeverityChange,
  onSeverityModeChange,
  onSeveritySortDirectionChange,
  onVerdictChange,
  needsReviewVerdicts,
  onAssigneeChange,
  onAssigneeModeChange,
  onAssigneeSortDirectionChange,
  onTagChange,
  onTagModeChange,
  onTagSortDirectionChange,
  onUpdatedAfterChange,
  onCreatedAfterChange,
  onCreatedTimeOfDayChange,
  onIncludeSubCasesChange,
  dropdownDefinitions,
  fieldDefinitions,
  durationDefinitions,
  visibleColumnIds,
  onToggleColumn,
  layout = "minimal",
  onLayoutChange,
  onDropdownFilterChange,
  onDropdownModeChange,
  onDropdownSortDirectionChange,
  totalFilteredCaseEstimate,
  isCountCapped = false,
  stageCounts,
  isCountsLoading,
  isCountsFetching,
  isCountsError = false,
  hasNextPage,
  isFetchingNextPage,
  onLoadMore,
  statusGroupQueries,
  expandedStatusGroups,
  onExpandedStatusGroupsChange,
  viewBar,
}: CasesLayoutProps) {
  const workspaceId = useWorkspaceId()
  const router = useRouter()
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [selectedCaseIds, setSelectedCaseIds] = useState<Set<string>>(new Set())
  const [isDeleting, setIsDeleting] = useState(false)
  const [isBulkUpdating, setIsBulkUpdating] = useState(false)
  const [isChangingParent, setIsChangingParent] = useState(false)
  const [caseToDelete, setCaseToDelete] = useState<CaseReadMinimal | null>(null)
  const [sidePanelCaseId, setSidePanelCaseId] = useState<string | null>(null)

  const { updateSelection, resetSelection } = useCaseSelection()
  const queryClient = useQueryClient()
  const { batchDeleteCases } = useBatchDeleteCases({ workspaceId })
  const { batchUpdateCases } = useBatchUpdateCases({ workspaceId })
  const { batchChangeCaseParent } = useBatchChangeCaseParent({ workspaceId })
  const { toast } = useToast()

  const handleSelectCase = useCallback(
    (id: string) => {
      setSelectedId(id)
      if (workspaceId) {
        router.push(caseHref(workspaceId, id))
      }
    },
    [workspaceId, router]
  )

  const handleCheckChange = useCallback((id: string, checked: boolean) => {
    setSelectedCaseIds((prev) => {
      const next = new Set(prev)
      if (checked) {
        next.add(id)
      } else {
        next.delete(id)
      }
      return next
    })
  }, [])

  const handleClearSelection = useCallback(() => {
    setSelectedCaseIds(new Set())
  }, [])

  const handleSelectAll = useCallback(() => {
    setSelectedCaseIds(new Set(cases.map((c) => c.id)))
  }, [cases])

  const handleDeselectAll = useCallback(() => {
    setSelectedCaseIds(new Set())
  }, [])

  /**
   * Run a batch action on the selection. On partial failure the succeeded
   * cases leave the selection, so a retry only targets the remainder.
   */
  const runSelectionBatch = useCallback(
    async ({
      request,
      verb,
      failureTitle,
      successTitle,
      successDescription,
      clearOnSuccess,
      setBusy,
      invalidate,
    }: {
      request: (chunk: string[]) => Promise<CaseBatchResponse>
      /** Past tense used in partial-failure toasts, e.g. "deleted". */
      verb: string
      failureTitle: string
      successTitle: string
      successDescription: string
      clearOnSuccess: boolean
      setBusy: (busy: boolean) => void
      invalidate: () => Promise<void>
    }) => {
      if (selectedCaseIds.size === 0) return
      const caseIds = Array.from(selectedCaseIds)
      setBusy(true)
      try {
        const result = await runChunkedCaseBatch(caseIds, request)
        const { succeededIds } = result
        if (result.error || result.failed > 0) {
          if (result.error) {
            console.error(`Failed batch case action (${verb}):`, result.error)
          }
          toast({
            variant: result.error ? "destructive" : "warning",
            title: result.error
              ? succeededIds.size > 0
                ? `${succeededIds.size} ${verb} before a request failed`
                : failureTitle
              : `${succeededIds.size} ${verb}, ${result.failed} failed`,
            description: result.error
              ? "Please retry the remaining cases."
              : (caseClosureMessage(result.errors[0]) ??
                result.errors[0] ??
                `Some selected cases could not be ${verb}.`),
          })
          // Keep selection changes made mid-flight; only drop what succeeded.
          setSelectedCaseIds(
            (prev) => new Set([...prev].filter((id) => !succeededIds.has(id)))
          )
        } else {
          toast({ title: successTitle, description: successDescription })
          if (clearOnSuccess) {
            setSelectedCaseIds(new Set())
          }
        }
      } finally {
        // Refetch once per bulk operation, not once per chunk.
        await invalidate()
        setBusy(false)
      }
    },
    [selectedCaseIds, toast]
  )

  const invalidateCases = useCallback(
    () => queryClient.invalidateQueries({ queryKey: ["cases"], exact: false }),
    [queryClient]
  )

  const handleBulkDelete = useCallback(
    () =>
      runSelectionBatch({
        request: (chunk) => batchDeleteCases({ case_ids: chunk }),
        verb: "deleted",
        failureTitle: "Failed to delete cases",
        successTitle: `${selectedCaseIds.size} case(s) deleted`,
        successDescription:
          "The selected cases have been deleted successfully.",
        clearOnSuccess: true,
        setBusy: setIsDeleting,
        invalidate: invalidateCases,
      }),
    [batchDeleteCases, invalidateCases, runSelectionBatch, selectedCaseIds]
  )

  const handleBulkUpdate = useCallback(
    (
      updates: Partial<CaseUpdate>,
      options?: { successTitle?: string; successDescription?: string }
    ) => {
      const count = selectedCaseIds.size
      return runSelectionBatch({
        request: (chunk) =>
          batchUpdateCases({ case_ids: chunk, update: updates }),
        verb: "updated",
        failureTitle: "Failed to update cases",
        successTitle:
          options?.successTitle ||
          `Updated ${count} case${count > 1 ? "s" : ""}`,
        successDescription:
          options?.successDescription ||
          "The selected cases have been updated successfully.",
        clearOnSuccess: false,
        setBusy: setIsBulkUpdating,
        // Also refetch an open case: its fields and durations changed too.
        invalidate: () => invalidateCaseListAndDetails(queryClient),
      })
    },
    [batchUpdateCases, queryClient, runSelectionBatch, selectedCaseIds]
  )

  const handleSetParent = useCallback(
    (parent: { id: string; short_id: string } | null) => {
      const count = selectedCaseIds.size
      return runSelectionBatch({
        request: (chunk) =>
          batchChangeCaseParent({
            caseIds: chunk,
            parentId: parent?.id ?? null,
          }),
        verb: "updated",
        failureTitle: parent
          ? "Failed to group cases"
          : "Failed to remove from parent",
        successTitle: parent
          ? `Grouped under ${parent.short_id}`
          : "Removed from parent",
        successDescription: `Applied to ${count} case${count === 1 ? "" : "s"}.`,
        clearOnSuccess: true,
        setBusy: setIsChangingParent,
        invalidate: () => invalidateCaseListAndDetails(queryClient),
      })
    },
    [batchChangeCaseParent, queryClient, runSelectionBatch, selectedCaseIds]
  )

  // Sync selection state with context
  useEffect(() => {
    if (selectedCaseIds.size > 0) {
      updateSelection({
        selectedCount: selectedCaseIds.size,
        selectedCaseIds: Array.from(selectedCaseIds),
        clearSelection: handleClearSelection,
        deleteSelected: handleBulkDelete,
        bulkUpdateSelectedCases: handleBulkUpdate,
        setParentForSelectedCases: handleSetParent,
        isDeleting,
        isUpdating: isBulkUpdating,
        isChangingParent,
      })
    } else {
      resetSelection()
    }
  }, [
    selectedCaseIds,
    handleClearSelection,
    handleBulkDelete,
    handleBulkUpdate,
    handleSetParent,
    isDeleting,
    isBulkUpdating,
    isChangingParent,
    resetSelection,
    updateSelection,
  ])

  // Reset selection when component unmounts
  useEffect(() => () => resetSelection(), [resetSelection])

  const selectedCaseIdsSet = useMemo(() => selectedCaseIds, [selectedCaseIds])
  const fieldMetadataById = useMemo<
    | ReadonlyMap<string, Pick<CaseFieldReadMinimal, "display_name" | "type">>
    | undefined
  >(() => {
    if (!fieldDefinitions) {
      return undefined
    }

    return new Map(
      fieldDefinitions.map((field) => [
        field.id,
        { display_name: field.display_name, type: field.type },
      ])
    )
  }, [fieldDefinitions])
  const durationNamesById = useMemo<
    ReadonlyMap<CaseDurationDefinitionRead["id"], string> | undefined
  >(() => {
    if (!durationDefinitions) {
      return undefined
    }

    return new Map(
      durationDefinitions.map((duration) => [duration.id, duration.name])
    )
  }, [durationDefinitions])

  const resolvedFilterMembers = filterMembers ?? members

  const fallbackAssignees = useMemo<WorkspaceAssignee[]>(() => {
    const knownIds = new Set(
      (resolvedFilterMembers ?? []).map((member) => member.user_id)
    )
    const byId = new Map<string, WorkspaceAssignee>()
    const collect = (list: CaseReadMinimal[]) => {
      for (const item of list) {
        const assignee = item.assignee
        if (!assignee || knownIds.has(assignee.id) || byId.has(assignee.id)) {
          continue
        }
        byId.set(assignee.id, {
          user_id: assignee.id,
          first_name: assignee.first_name ?? null,
          last_name: assignee.last_name ?? null,
          email: assignee.email,
        })
      }
    }
    collect(cases)
    if (statusGroupQueries) {
      for (const group of Object.values(statusGroupQueries)) {
        if (group) collect(group.cases)
      }
    }
    return Array.from(byId.values())
  }, [cases, resolvedFilterMembers, statusGroupQueries])

  const handleDeleteRequest = useCallback((caseData: CaseReadMinimal) => {
    setCaseToDelete(caseData)
  }, [])

  const headerProps = {
    searchQuery: filters.searchQuery,
    appliedSearchQuery,
    effectiveHierarchy,
    isSearchPending,
    onSearchChange,
    searchMode: filters.searchMode,
    onSearchModeChange,
    sortBy: filters.sortBy,
    onSortByChange,
    statusFilter: filters.statusFilter,
    onStatusChange,
    statusMode: filters.statusMode,
    onStatusModeChange,
    priorityFilter: filters.priorityFilter,
    onPriorityChange,
    priorityMode: filters.priorityMode,
    onPriorityModeChange,
    prioritySortDirection: filters.prioritySortDirection,
    onPrioritySortDirectionChange,
    severityFilter: filters.severityFilter,
    onSeverityChange,
    severityMode: filters.severityMode,
    onSeverityModeChange,
    severitySortDirection: filters.severitySortDirection,
    onSeveritySortDirectionChange,
    verdictFilter: filters.verdictFilter,
    onVerdictChange,
    needsReviewVerdicts,
    assigneeFilter: filters.assigneeFilter,
    onAssigneeChange,
    assigneeMode: filters.assigneeMode,
    onAssigneeModeChange,
    assigneeSortDirection: filters.assigneeSortDirection,
    onAssigneeSortDirectionChange,
    tagFilter: filters.tagFilter,
    onTagChange,
    tagMode: filters.tagMode,
    onTagModeChange,
    tagSortDirection: filters.tagSortDirection,
    onTagSortDirectionChange,
    updatedAfter: filters.updatedAfter,
    onUpdatedAfterChange,
    createdAfter: filters.createdAfter,
    onCreatedAfterChange,
    createdTimeOfDay: filters.createdTimeOfDay,
    onCreatedTimeOfDayChange,
    includeSubCases: filters.includeSubCases,
    onIncludeSubCasesChange,
    members: resolvedFilterMembers,
    fallbackAssignees,
    tags,
    dropdownDefinitions,
    fieldDefinitions,
    durationDefinitions,
    visibleColumnIds,
    onToggleColumn,
    layout,
    onLayoutChange,
    dropdownFilters: filters.dropdownFilters,
    onDropdownFilterChange,
    onDropdownModeChange,
    onDropdownSortDirectionChange,
    viewBar,
    totalCaseCount: cases.length,
    displayCaseCount: totalFilteredCaseEstimate,
    isDisplayCaseCountCapped: isCountCapped,
    isCountsError,
    selectedCount: selectedCaseIds.size,
    onSelectAll: handleSelectAll,
    onDeselectAll: handleDeselectAll,
  }

  const hasExplicitSort =
    filters.sortBy.field !== DEFAULT_CASE_SORT.field ||
    filters.sortBy.direction !== DEFAULT_CASE_SORT.direction ||
    Boolean(filters.prioritySortDirection) ||
    Boolean(filters.severitySortDirection) ||
    Boolean(filters.assigneeSortDirection) ||
    Boolean(filters.tagSortDirection) ||
    Object.values(filters.dropdownFilters).some((filter) =>
      Boolean(filter.sortDirection)
    )

  const exactMatch = cases.find((caseData) => caseData.is_exact_match)
  const filteredCases = cases.filter((caseData) => !caseData.is_exact_match)
  const filteredStageCounts = stageCounts ? { ...stageCounts } : null
  const exactMatchInFilters = exactMatch && !exactMatch.is_outside_filters
  if (exactMatchInFilters && filteredStageCounts) {
    const status = exactMatch.status
    filteredStageCounts[status] = Math.max(
      0,
      (filteredStageCounts[status] ?? 0) - 1
    )
  }
  // A capped total is a lower bound, so the promoted exact match stays in it.
  const ordinaryTotal =
    totalFilteredCaseEstimate === null || isCountCapped
      ? totalFilteredCaseEstimate
      : Math.max(0, totalFilteredCaseEstimate - (exactMatchInFilters ? 1 : 0))
  const displayOrderedCases = [
    ...(exactMatch ? [exactMatch] : []),
    ...(layout === "columns"
      ? filteredCases
      : orderCasesForDisplay(filteredCases, hasExplicitSort)),
  ]

  const exactMatchLabel = exactMatch ? (
    <p className="px-4 py-2 text-xs text-muted-foreground">
      Exact match
      {exactMatch.is_outside_filters && " · Outside current filters"}
    </p>
  ) : null

  const handleOpenInSidePanel = useCallback((caseData: CaseReadMinimal) => {
    setSidePanelCaseId(caseData.id)
  }, [])

  const handleCloseSidePanel = useCallback(() => {
    setSidePanelCaseId(null)
  }, [])

  const lastSidePanelStatusRef = useRef<StatusGroup | null>(null)
  const activeSidePanelCase = useMemo(
    () =>
      sidePanelCaseId
        ? displayOrderedCases.find(
            (caseItem) => caseItem.id === sidePanelCaseId
          )
        : undefined,
    [displayOrderedCases, sidePanelCaseId]
  )
  if (activeSidePanelCase) {
    lastSidePanelStatusRef.current = activeSidePanelCase.status
  } else if (!sidePanelCaseId) {
    lastSidePanelStatusRef.current = null
  }
  const sidePanelGroupQuery =
    statusGroupQueries && lastSidePanelStatusRef.current
      ? statusGroupQueries[lastSidePanelStatusRef.current]
      : undefined
  const sidePanelCases = sidePanelGroupQuery
    ? sidePanelGroupQuery.cases
    : displayOrderedCases
  const sidePanelHasNextPage = sidePanelGroupQuery
    ? sidePanelGroupQuery.hasNextPage
    : hasNextPage
  const sidePanelIsFetchingNextPage = sidePanelGroupQuery
    ? sidePanelGroupQuery.isFetchingNextPage
    : isFetchingNextPage
  const sidePanelOnLoadMore = sidePanelGroupQuery
    ? sidePanelGroupQuery.fetchNextPage
    : onLoadMore

  const isPerGroupEmpty =
    statusGroupQueries !== undefined &&
    cases.length === 0 &&
    !isCountsLoading &&
    totalFilteredCaseEstimate === 0
  const isEmptyList =
    statusGroupQueries !== undefined ? isPerGroupEmpty : cases.length === 0

  return (
    <DeleteCaseAlertDialog
      selectedCase={caseToDelete}
      setSelectedCase={setCaseToDelete}
    >
      <div className="flex size-full flex-col">
        <CasesHeader {...headerProps} />
        {isLoading ? (
          <div className="flex flex-1 items-center justify-center">
            <CenteredSpinner />
          </div>
        ) : isQueryTimeoutError(error) ? (
          <div className="flex flex-1 p-6">
            <Empty>
              <EmptyHeader>
                <EmptyMedia variant="icon">
                  <TimerOffIcon className="size-5 text-muted-foreground/60" />
                </EmptyMedia>
                <EmptyTitle>Search took too long</EmptyTitle>
                <EmptyDescription>
                  Try a more specific search term or narrow the filters.
                </EmptyDescription>
              </EmptyHeader>
            </Empty>
          </div>
        ) : error ? (
          <div className="flex flex-1 items-center justify-center">
            <span className="text-sm text-red-500">
              Failed to load cases: {getApiErrorDetail(error) ?? error.message}
            </span>
          </div>
        ) : isEmptyList ? (
          <div className="flex flex-1 flex-col items-center justify-center gap-3 p-4">
            <p className="text-sm text-muted-foreground">
              {hasNextPage
                ? "No cases loaded yet."
                : "No cases match the current filters."}
            </p>
            {hasNextPage && (
              <Button
                variant="outline"
                size="sm"
                disabled={isFetchingNextPage}
                onClick={onLoadMore}
              >
                {isFetchingNextPage ? "Loading cases..." : "Load more cases"}
              </Button>
            )}
          </div>
        ) : layout === "columns" ? (
          <div className="flex min-h-0 flex-1 flex-col">
            <CasesTable
              cases={filteredCases}
              exactMatch={exactMatch}
              exactMatchLabel={exactMatchLabel}
              selectedId={sidePanelCaseId ?? selectedId}
              selectedCaseIds={selectedCaseIdsSet}
              onSelect={handleSelectCase}
              onCheckChange={handleCheckChange}
              onDeleteRequest={handleDeleteRequest}
              onOpenInSidePanel={handleOpenInSidePanel}
              tags={tags}
              members={members}
              dropdownDefinitions={dropdownDefinitions}
              fieldMetadataById={fieldMetadataById}
              durationNamesById={durationNamesById}
              visibleColumnIds={visibleColumnIds}
              sortBy={filters.sortBy}
              onSortByChange={onSortByChange}
              hasNextPage={hasNextPage}
              isFetchingNextPage={isFetchingNextPage}
              onLoadMore={onLoadMore}
            />
          </div>
        ) : (
          <div className="flex min-h-0 flex-1 flex-col">
            {exactMatch && (
              <section aria-label="Exact match" className="shrink-0 border-b">
                {exactMatchLabel}
                <div className="ml-[18px]">
                  <CaseItem
                    caseData={exactMatch}
                    isSelected={
                      (sidePanelCaseId ?? selectedId) === exactMatch.id
                    }
                    isChecked={selectedCaseIdsSet.has(exactMatch.id)}
                    onCheckChange={(checked) =>
                      handleCheckChange(exactMatch.id, checked)
                    }
                    onClick={() => handleSelectCase(exactMatch.id)}
                    onDeleteRequest={handleDeleteRequest}
                    onOpenInSidePanel={handleOpenInSidePanel}
                    tags={tags}
                    members={members}
                    dropdownDefinitions={dropdownDefinitions}
                    fieldMetadataById={fieldMetadataById}
                    durationNamesById={durationNamesById}
                    visibleColumnIds={visibleColumnIds}
                  />
                </div>
              </section>
            )}
            <CasesAccordion
              workspaceId={workspaceId}
              cases={filteredCases}
              selectedId={sidePanelCaseId ?? selectedId}
              selectedCaseIds={selectedCaseIdsSet}
              onSelect={handleSelectCase}
              onCheckChange={handleCheckChange}
              onDeleteRequest={handleDeleteRequest}
              onOpenInSidePanel={handleOpenInSidePanel}
              tags={tags}
              members={members}
              dropdownDefinitions={dropdownDefinitions}
              fieldMetadataById={fieldMetadataById}
              durationNamesById={durationNamesById}
              visibleColumnIds={visibleColumnIds}
              prioritySortDirection={filters.prioritySortDirection}
              severitySortDirection={filters.severitySortDirection}
              assigneeSortDirection={filters.assigneeSortDirection}
              tagSortDirection={filters.tagSortDirection}
              hasExplicitSort={hasExplicitSort}
              statusFilter={filters.statusFilter}
              statusMode={filters.statusMode}
              totalFilteredCaseEstimate={ordinaryTotal}
              isCountCapped={isCountCapped}
              stageCounts={filteredStageCounts}
              isCountsLoading={isCountsLoading}
              isCountsFetching={isCountsFetching}
              hasNextPage={hasNextPage}
              isFetchingNextPage={isFetchingNextPage}
              onLoadMore={onLoadMore}
              expandedGroups={expandedStatusGroups}
              onExpandedGroupsChange={onExpandedStatusGroupsChange}
              statusGroupQueries={statusGroupQueries}
            />
          </div>
        )}
      </div>
      {workspaceId && !isLoading && !error && (
        <CaseSidePanel
          caseId={sidePanelCaseId}
          cases={sidePanelCases}
          workspaceId={workspaceId}
          onCaseChange={setSidePanelCaseId}
          onClose={handleCloseSidePanel}
          hasNextPage={sidePanelHasNextPage}
          isFetchingNextPage={sidePanelIsFetchingNextPage}
          onLoadMore={sidePanelOnLoadMore}
        />
      )}
    </DeleteCaseAlertDialog>
  )
}
