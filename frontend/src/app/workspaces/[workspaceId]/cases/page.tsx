"use client"

import { useSearchParams } from "next/navigation"
import { useMemo } from "react"
import type {
  CaseDropdownDefinitionRead,
  CaseDurationDefinitionRead,
  CaseFieldReadMinimal,
  CaseListLayout,
  CaseTagRead,
  WorkspaceAssignee,
} from "@/client"
import { CaseViewHeaderPortal } from "@/components/cases/case-view-header-slot"
import {
  CaseViewActions,
  CaseViewChips,
  CaseViewEditorPanel,
  CaseViewMenu,
  useCaseViewEditor,
} from "@/components/cases/case-view-switcher"
import { useExpandedCaseStatusGroups } from "@/components/cases/cases-accordion"
import type { CasesViewBar } from "@/components/cases/cases-header"
import { CasesLayout } from "@/components/cases/cases-layout"
import { CenteredSpinner } from "@/components/loading/spinner"
import { Button } from "@/components/ui/button"
import { useCaseColumnVisibility } from "@/hooks/use-case-column-visibility"
import { usePersonalCaseListLayout } from "@/hooks/use-case-list-layout"
import { useCaseTriageSettings } from "@/hooks/use-case-triage"
import {
  type ActiveCaseView,
  useActiveCaseView,
  useCaseViewControls,
  useViewColumns,
  useViewLayout,
  VIEW_PARAM,
} from "@/hooks/use-case-view-state"
import { useCases } from "@/hooks/use-cases"
import { useEntitlements } from "@/hooks/use-entitlements"
import {
  useWorkspaceAssigneeFilterOptions,
  useWorkspaceDetails,
} from "@/hooks/use-workspace"
import {
  durationColumnId,
  parseDurationColumnId,
} from "@/lib/cases/duration-columns"
import {
  useCaseDropdownDefinitions,
  useCaseDurationDefinitions,
  useCaseFields,
  useCaseTagCatalog,
} from "@/lib/hooks"
import { useWorkspaceId } from "@/providers/workspace-id"

export default function CasesPage() {
  const workspaceId = useWorkspaceId()
  const {
    hasEntitlement,
    hasEntitlementData,
    isLoading: entitlementsLoading,
  } = useEntitlements()
  const caseAddonsEnabled = hasEntitlement("case_addons")

  const { assignees, filterAssignees } =
    useWorkspaceAssigneeFilterOptions(workspaceId)
  const { caseTags } = useCaseTagCatalog(workspaceId)
  const { dropdownDefinitions, dropdownDefinitionsIsFetching } =
    useCaseDropdownDefinitions(workspaceId, caseAddonsEnabled)
  const { caseFields, caseFieldsIsFetching } = useCaseFields(workspaceId)
  const { caseDurationDefinitions, caseDurationDefinitionsIsFetching } =
    useCaseDurationDefinitions(workspaceId, caseAddonsEnabled)

  // Avoid pruning persisted selections until entitlement and field metadata
  // have both resolved from the current fetch; stale cached definitions during
  // a refetch could otherwise erase still-valid stored choices.
  const knownColumnIds = useMemo<Set<string> | undefined>(() => {
    if (!hasEntitlementData) {
      return undefined
    }
    if (caseFields === undefined || caseFieldsIsFetching) {
      return undefined
    }
    if (
      caseAddonsEnabled &&
      (dropdownDefinitions === undefined || dropdownDefinitionsIsFetching)
    ) {
      return undefined
    }
    if (
      caseAddonsEnabled &&
      (caseDurationDefinitions === undefined ||
        caseDurationDefinitionsIsFetching)
    ) {
      return undefined
    }

    const ids = new Set<string>()
    if (caseAddonsEnabled && dropdownDefinitions) {
      for (const d of dropdownDefinitions) ids.add(`dropdown:${d.ref}`)
    }
    if (caseFields) {
      for (const f of caseFields) {
        if (!f.reserved) ids.add(`field:${f.id}`)
      }
    }
    if (caseAddonsEnabled && caseDurationDefinitions) {
      for (const d of caseDurationDefinitions) ids.add(durationColumnId(d.id))
    }
    return ids
  }, [
    hasEntitlementData,
    dropdownDefinitions,
    dropdownDefinitionsIsFetching,
    caseFields,
    caseFieldsIsFetching,
    caseDurationDefinitions,
    caseDurationDefinitionsIsFetching,
    caseAddonsEnabled,
  ])

  const {
    visibleColumnIds: personalColumnIds,
    toggleColumn: togglePersonalColumn,
  } = useCaseColumnVisibility(workspaceId, knownColumnIds)
  const { workspace, workspaceLoading } = useWorkspaceDetails()
  const personalLayout = usePersonalCaseListLayout(
    workspaceId,
    workspace?.settings?.default_case_layout
  )
  // Case views are an enterprise feature (case add-ons).
  const viewsEnabled = caseAddonsEnabled
  const defaultCaseViewId = workspace?.settings?.default_case_view_id ?? null
  const activeView = useActiveCaseView(
    workspaceId,
    viewsEnabled,
    defaultCaseViewId
  )
  const searchParams = useSearchParams()
  const hasViewParam = Boolean(searchParams?.get(VIEW_PARAM))

  // A ?view= link (or a configured workspace default view) waits for its view
  // before mounting the list, so the list starts from the view's filters and
  // never shows another search first. Until workspace settings and entitlements
  // load, it is not yet known whether a view applies.
  if (
    (!hasViewParam && workspaceLoading) ||
    ((hasViewParam || defaultCaseViewId !== null) && entitlementsLoading)
  ) {
    return <CenteredSpinner />
  }
  const defaultFailedOpen = activeView.isUsingDefault && activeView.isError
  if (activeView.viewId !== null && !activeView.mapped && !defaultFailedOpen) {
    return (
      <div className="flex size-full items-center justify-center">
        {activeView.isError ? (
          <div className="flex flex-col items-center gap-2 text-sm text-muted-foreground">
            <span>View not found</span>
            <Button
              size="sm"
              variant="outline"
              onClick={() => activeView.selectView(null)}
            >
              Back to cases
            </Button>
          </div>
        ) : (
          <CenteredSpinner />
        )}
      </div>
    )
  }

  const effectiveActiveView: ActiveCaseView = defaultFailedOpen
    ? {
        ...activeView,
        viewId: null,
        view: null,
        mapped: null,
      }
    : activeView

  return (
    <CasesPageBody
      // One list per view: switching views starts fresh from that view's
      // filters, and closing a view starts again from the user's own.
      key={effectiveActiveView.viewId ?? "personal"}
      workspaceId={workspaceId}
      viewsEnabled={viewsEnabled}
      activeView={effectiveActiveView}
      caseAddonsEnabled={caseAddonsEnabled}
      members={assignees}
      filterMembers={filterAssignees}
      caseTags={caseTags}
      dropdownDefinitions={dropdownDefinitions}
      caseFields={caseFields}
      caseDurationDefinitions={caseDurationDefinitions}
      knownColumnIds={knownColumnIds}
      personalColumnIds={personalColumnIds}
      togglePersonalColumn={togglePersonalColumn}
      personalLayout={personalLayout.layout}
      setPersonalLayout={personalLayout.setLayout}
    />
  )
}

interface CasesPageBodyProps {
  workspaceId: string
  /** Whether case views are available (the case add-ons entitlement). */
  viewsEnabled: boolean
  activeView: ActiveCaseView
  caseAddonsEnabled: boolean
  members: WorkspaceAssignee[] | undefined
  filterMembers: WorkspaceAssignee[] | undefined
  caseTags: CaseTagRead[] | undefined
  dropdownDefinitions: CaseDropdownDefinitionRead[] | undefined
  caseFields: CaseFieldReadMinimal[] | undefined
  caseDurationDefinitions: CaseDurationDefinitionRead[] | undefined
  knownColumnIds: Set<string> | undefined
  personalColumnIds: string[]
  togglePersonalColumn: (columnId: string) => void
  personalLayout: CaseListLayout
  setPersonalLayout: (layout: CaseListLayout) => void
}

/** The case list for one view, or for the user's own filters. */
function CasesPageBody({
  workspaceId,
  viewsEnabled,
  activeView,
  caseAddonsEnabled,
  members,
  filterMembers,
  caseTags,
  dropdownDefinitions,
  caseFields,
  caseDurationDefinitions,
  knownColumnIds,
  personalColumnIds,
  togglePersonalColumn,
  personalLayout,
  setPersonalLayout,
}: CasesPageBodyProps) {
  const viewColumns = useViewColumns({
    view: activeView.view,
    personalColumns: personalColumnIds,
    togglePersonalColumn,
    knownColumnIds,
  })
  const { visibleColumnIds } = viewColumns
  const viewLayout = useViewLayout({
    view: activeView.view,
    personalLayout,
    setPersonalLayout,
  })

  const selectedFieldIds = useMemo(() => {
    const validFieldIds = new Set(
      (caseFields ?? [])
        .filter((field) => !field.reserved)
        .map((field) => field.id)
    )
    return visibleColumnIds
      .filter((columnId) => columnId.startsWith("field:"))
      .map((columnId) => columnId.slice("field:".length))
      .filter((fieldId) => validFieldIds.has(fieldId))
  }, [caseFields, visibleColumnIds])

  // Compute only the durations shown as columns, not every definition.
  const durationDefinitionIds = useMemo(() => {
    if (!caseAddonsEnabled || !caseDurationDefinitions) {
      return []
    }
    const definitionIds = new Set(
      caseDurationDefinitions.map((definition) => definition.id)
    )
    return visibleColumnIds
      .map(parseDurationColumnId)
      .filter(
        (definitionId): definitionId is string =>
          definitionId !== null && definitionIds.has(definitionId)
      )
  }, [caseAddonsEnabled, caseDurationDefinitions, visibleColumnIds])

  const [expandedStatusGroups, setExpandedStatusGroups] =
    useExpandedCaseStatusGroups(workspaceId)

  const casesResult = useCases({
    fieldIds: selectedFieldIds,
    durationDefinitionIds,
    view: activeView.mapped ?? undefined,
    groupByStatus: viewLayout.effectiveLayout === "minimal",
    expandedStatusGroups,
  })
  const viewControls = useCaseViewControls({
    workspaceId,
    active: activeView,
    cases: casesResult,
    viewColumns,
    personalColumns: personalColumnIds,
    viewLayout,
    personalLayout,
  })
  const viewEditor = useCaseViewEditor()
  const { triageSettings } = useCaseTriageSettings(workspaceId)
  const {
    cases,
    isLoading,
    error,
    filters,
    appliedSearchQuery,
    effectiveHierarchy,
    isSearchPending,
    setSearchMode,
    setSearchQuery,
    setSortBy,
    setStatusFilter,
    setStatusMode,
    setPriorityFilter,
    setPriorityMode,
    setPrioritySortDirection,
    setSeverityFilter,
    setSeverityMode,
    setSeveritySortDirection,
    setVerdictFilter,
    setAssigneeFilter,
    setAssigneeMode,
    setAssigneeSortDirection,
    setTagFilter,
    setTagMode,
    setTagSortDirection,
    setDropdownFilter,
    setDropdownMode,
    setDropdownSortDirection,
    setUpdatedAfter,
    setCreatedAfter,
    setCreatedTimeOfDay,
    setIncludeSubCases,
    totalFilteredCaseEstimate,
    isCountCapped,
    stageCounts,
    isCountsLoading,
    isCountsFetching,
    isCountsError,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
    statusGroupQueries,
  } = casesResult

  const viewBar: CasesViewBar = {
    panel: viewEditor.mode && (
      <CaseViewEditorPanel
        key={
          viewEditor.mode.kind === "create"
            ? "create"
            : `${viewEditor.mode.kind}-${viewEditor.mode.view.id}`
        }
        workspaceId={workspaceId}
        controls={viewControls}
        editor={viewEditor}
        mode={viewEditor.mode}
      />
    ),
    chips: <CaseViewChips controls={viewControls} />,
    renderActions: ({ hasFilters, clearFilters }) => (
      <CaseViewActions
        controls={viewControls}
        editor={viewEditor}
        hasFilters={hasFilters}
        clearFilters={clearFilters}
      />
    ),
  }

  return (
    <div className="size-full overflow-hidden">
      {viewsEnabled && (
        <CaseViewHeaderPortal>
          <CaseViewMenu
            workspaceId={workspaceId}
            controls={viewControls}
            editor={viewEditor}
          />
        </CaseViewHeaderPortal>
      )}
      <CasesLayout
        cases={cases}
        isLoading={isLoading}
        error={error}
        filters={filters}
        appliedSearchQuery={appliedSearchQuery}
        effectiveHierarchy={effectiveHierarchy}
        isSearchPending={isSearchPending}
        members={members}
        filterMembers={filterMembers}
        tags={caseTags}
        onSearchModeChange={setSearchMode}
        onSearchChange={setSearchQuery}
        onSortByChange={setSortBy}
        onStatusChange={setStatusFilter}
        onStatusModeChange={setStatusMode}
        onPriorityChange={setPriorityFilter}
        onPriorityModeChange={setPriorityMode}
        onPrioritySortDirectionChange={setPrioritySortDirection}
        onSeverityChange={setSeverityFilter}
        onSeverityModeChange={setSeverityMode}
        onSeveritySortDirectionChange={setSeveritySortDirection}
        onVerdictChange={setVerdictFilter}
        needsReviewVerdicts={triageSettings?.needs_review_verdicts}
        onAssigneeChange={setAssigneeFilter}
        onAssigneeModeChange={setAssigneeMode}
        onAssigneeSortDirectionChange={setAssigneeSortDirection}
        onTagChange={setTagFilter}
        onTagModeChange={setTagMode}
        onTagSortDirectionChange={setTagSortDirection}
        onUpdatedAfterChange={setUpdatedAfter}
        onCreatedAfterChange={setCreatedAfter}
        onCreatedTimeOfDayChange={setCreatedTimeOfDay}
        onIncludeSubCasesChange={setIncludeSubCases}
        dropdownDefinitions={
          caseAddonsEnabled ? dropdownDefinitions : undefined
        }
        fieldDefinitions={caseFields}
        durationDefinitions={
          caseAddonsEnabled ? caseDurationDefinitions : undefined
        }
        visibleColumnIds={visibleColumnIds}
        onToggleColumn={viewColumns.toggleColumn}
        layout={viewLayout.effectiveLayout}
        onLayoutChange={viewLayout.setLayout}
        onDropdownFilterChange={setDropdownFilter}
        onDropdownModeChange={setDropdownMode}
        onDropdownSortDirectionChange={setDropdownSortDirection}
        totalFilteredCaseEstimate={totalFilteredCaseEstimate}
        isCountCapped={isCountCapped}
        stageCounts={stageCounts}
        isCountsLoading={isCountsLoading}
        isCountsFetching={isCountsFetching}
        isCountsError={isCountsError}
        hasNextPage={hasNextPage}
        isFetchingNextPage={isFetchingNextPage}
        onLoadMore={fetchNextPage}
        statusGroupQueries={statusGroupQueries}
        expandedStatusGroups={expandedStatusGroups}
        onExpandedStatusGroupsChange={setExpandedStatusGroups}
        viewBar={viewsEnabled ? viewBar : undefined}
      />
    </div>
  )
}
