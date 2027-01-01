"use client"

import {
  ArrowDownIcon,
  ArrowUpIcon,
  CalendarIcon,
  Check,
  CircleSlashIcon,
  ClockIcon,
  EyeIcon,
  ListIcon,
  ScaleIcon,
  SearchIcon,
  ShieldAlertIcon,
  SignalHighIcon,
  SignalIcon,
  TagIcon,
  TextCursorInputIcon,
  UserIcon,
  WholeWordIcon,
} from "lucide-react"
import { type ComponentType, type ReactNode, useMemo } from "react"
import type {
  CaseDropdownDefinitionRead,
  CaseDurationDefinitionRead,
  CaseFieldReadMinimal,
  CaseListLayout,
  CasePriority,
  CaseSeverity,
  CaseStatus,
  CasesSearchCasesData,
  CaseTagRead,
  CaseVerdict,
  WorkspaceAssignee,
} from "@/client"

import {
  getCategoryTextClass,
  PRIORITIES,
  SEVERITIES,
  STATUSES,
  VERDICTS,
} from "@/components/cases/case-categories"
import { CaseColumnPicker } from "@/components/cases/case-column-picker"
import {
  CaseAddFilterMenu,
  CaseDateFilterChip,
  type CaseFilterProperty,
  CaseMultiFilterChip,
  CaseTimeOfDayFilterChip,
  isDateFilterActive,
  TimeOfDayFilterOptions,
} from "@/components/cases/case-filter-chips"
import {
  DropdownDefinitionIcon,
  getDropdownFilterOptions,
  isDropdownFilterActive,
} from "@/components/cases/case-more-filters-menu"
import { UNASSIGNED } from "@/components/cases/case-panel-selectors"
import {
  type CaseSortField,
  type CaseSortValue,
  DEFAULT_CASE_SORT,
} from "@/components/cases/case-sort"
import { CaseClearFiltersButton } from "@/components/cases/case-view-switcher"
import type {
  FilterMode,
  FilterOption,
  SortDirection,
} from "@/components/filters/filter-multi-select"
import { ListHeaderSearch } from "@/components/list-header-search"
import { Avatar, AvatarFallback } from "@/components/ui/avatar"
import { Button } from "@/components/ui/button"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
} from "@/components/ui/select"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  ALL_CASE_VERDICTS,
  type CaseDateFilterValue,
  type CaseTimeOfDayFilter,
  CURRENT_USER,
  DEFAULT_CREATED_PRESET,
  type DropdownFilterState,
} from "@/lib/case-query"
import { formatCaseCount } from "@/lib/cases/case-count"
import { cn } from "@/lib/utils"

const CASE_SORT_OPTIONS: Array<{
  value: CaseSortField
  label: string
  icon: ComponentType<{ className?: string }>
}> = [
  { value: "updated_at", label: "Updated", icon: ClockIcon },
  { value: "created_at", label: "Created", icon: CalendarIcon },
  { value: "priority", label: "Priority", icon: SignalHighIcon },
  { value: "severity", label: "Severity", icon: ShieldAlertIcon },
  { value: "status", label: "Status", icon: SignalIcon },
  { value: "tasks", label: "Tasks", icon: ListIcon },
  { value: "assignee", label: "Assignee", icon: UserIcon },
  { value: "tags", label: "Tags", icon: TagIcon },
]

function isDefaultCaseSort(value: CaseSortValue): boolean {
  return (
    value.field === DEFAULT_CASE_SORT.field &&
    value.direction === DEFAULT_CASE_SORT.direction
  )
}

function toVerdicts(values: string[]): CaseVerdict[] {
  return ALL_CASE_VERDICTS.filter((verdict) => values.includes(verdict))
}

/** The verdict filter only includes, so its chip has no mode to change. */
function noMode() {}

/** Filters the list to the verdicts that need review; again to remove it. */
function NeedsReviewPreset({
  verdicts,
  value,
  onChange,
}: {
  verdicts: readonly CaseVerdict[]
  value: CaseVerdict[]
  onChange: (value: CaseVerdict[]) => void
}) {
  const active =
    value.length === verdicts.length &&
    verdicts.every((verdict) => value.includes(verdict))
  const labels = verdicts.map((verdict) => VERDICTS[verdict].label).join(", ")
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      aria-pressed={active}
      title={`Cases with a verdict set to need review in triage settings: ${labels}`}
      onClick={() => onChange(active ? [] : [...verdicts])}
      className="h-6 gap-1.5 px-2 text-xs font-medium shadow-none aria-pressed:bg-accent"
    >
      <EyeIcon aria-hidden className="size-3.5 text-muted-foreground" />
      Needs review
    </Button>
  )
}

const SEARCH_MODE_LABELS = {
  full_text: "Full-text search",
  literal: "Substring search",
} as const

function CaseSearchModeToggle({
  value,
  onChange,
}: {
  value: "full_text" | "literal"
  onChange: (mode: "full_text" | "literal") => void
}) {
  const Icon = value === "literal" ? TextCursorInputIcon : WholeWordIcon
  const next = value === "literal" ? "full_text" : "literal"
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            aria-label={`${SEARCH_MODE_LABELS[value]}, switch to ${SEARCH_MODE_LABELS[next].toLowerCase()}`}
            onClick={() => onChange(next)}
            className="flex size-6 items-center justify-center rounded-md border border-input bg-transparent text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground"
          >
            <Icon className="size-3.5" />
          </button>
        </TooltipTrigger>
        <TooltipContent>{SEARCH_MODE_LABELS[value]}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  )
}

interface CaseSortSelectProps {
  value: CaseSortValue
  allowRelevance?: boolean
  onChange: (value: CaseSortValue) => void
}

function CaseSortSelect({
  value,
  onChange,
  allowRelevance,
}: CaseSortSelectProps) {
  const options: typeof CASE_SORT_OPTIONS = allowRelevance
    ? [
        { value: "relevance" as const, label: "Relevance", icon: SearchIcon },
        ...CASE_SORT_OPTIONS,
      ]
    : CASE_SORT_OPTIONS
  const selectedLabel =
    options.find((option) => option.value === value.field)?.label ?? "Updated"

  return (
    <div className="inline-flex items-center rounded-md border border-input bg-transparent">
      <Select
        value={value.field}
        onValueChange={(nextField) =>
          onChange({
            field: nextField as CaseSortField,
            direction: nextField === "relevance" ? "desc" : value.direction,
          })
        }
      >
        <SelectTrigger
          aria-label="Case sort field"
          className="h-6 w-[140px] rounded-r-none border-0 bg-transparent px-2 text-xs font-medium shadow-none focus:ring-1 focus:ring-inset focus:ring-ring"
        >
          <span className="text-muted-foreground">Sort by</span>
          <span className="text-foreground">{selectedLabel}</span>
        </SelectTrigger>
        <SelectContent align="start">
          {options.map((option) => {
            const Icon = option.icon
            return (
              <SelectItem
                key={option.value}
                value={option.value}
                textValue={option.label}
              >
                <span className="flex items-center gap-2">
                  <Icon className="size-3.5 text-muted-foreground" />
                  <span>{option.label}</span>
                </span>
              </SelectItem>
            )
          })}
        </SelectContent>
      </Select>
      <button
        type="button"
        disabled={value.field === "relevance"}
        className="flex h-6 w-7 items-center justify-center border-l border-input text-muted-foreground transition-colors hover:bg-muted/50 hover:text-foreground"
        onClick={() =>
          onChange({
            field: value.field,
            direction: value.direction === "asc" ? "desc" : "asc",
          })
        }
        aria-label={
          value.direction === "asc" ? "Sort ascending" : "Sort descending"
        }
      >
        {value.direction === "asc" ? (
          <ArrowUpIcon className="size-3.5" />
        ) : (
          <ArrowDownIcon className="size-3.5" />
        )}
      </button>
    </div>
  )
}

interface CasesHeaderProps {
  searchQuery: string
  searchMode?: "full_text" | "literal"
  onSearchModeChange?: (mode: "full_text" | "literal") => void
  appliedSearchQuery: string
  effectiveHierarchy: NonNullable<CasesSearchCasesData["hierarchy"]>
  isSearchPending: boolean
  onSearchChange: (query: string) => void
  sortBy: CaseSortValue
  onSortByChange: (value: CaseSortValue) => void
  statusFilter: CaseStatus[]
  onStatusChange: (value: CaseStatus[]) => void
  statusMode: FilterMode
  onStatusModeChange: (mode: FilterMode) => void
  priorityFilter: CasePriority[]
  onPriorityChange: (value: CasePriority[]) => void
  priorityMode: FilterMode
  onPriorityModeChange: (mode: FilterMode) => void
  prioritySortDirection?: SortDirection
  onPrioritySortDirectionChange?: (direction: SortDirection) => void
  severityFilter: CaseSeverity[]
  onSeverityChange: (value: CaseSeverity[]) => void
  severityMode: FilterMode
  onSeverityModeChange: (mode: FilterMode) => void
  severitySortDirection?: SortDirection
  onSeveritySortDirectionChange?: (direction: SortDirection) => void
  verdictFilter: CaseVerdict[]
  onVerdictChange: (value: CaseVerdict[]) => void
  /** Verdicts the Needs review preset filters to; no preset without them. */
  needsReviewVerdicts?: readonly CaseVerdict[]
  assigneeFilter: string[]
  onAssigneeChange: (value: string[]) => void
  assigneeMode: FilterMode
  onAssigneeModeChange: (mode: FilterMode) => void
  assigneeSortDirection?: SortDirection
  onAssigneeSortDirectionChange?: (direction: SortDirection) => void
  tagFilter: string[]
  onTagChange: (value: string[]) => void
  tagMode: FilterMode
  onTagModeChange: (mode: FilterMode) => void
  tagSortDirection?: SortDirection
  onTagSortDirectionChange?: (direction: SortDirection) => void
  updatedAfter: CaseDateFilterValue
  onUpdatedAfterChange: (value: CaseDateFilterValue) => void
  createdAfter: CaseDateFilterValue
  onCreatedAfterChange: (value: CaseDateFilterValue) => void
  createdTimeOfDay?: CaseTimeOfDayFilter | null
  onCreatedTimeOfDayChange?: (value: CaseTimeOfDayFilter | null) => void
  includeSubCases?: boolean
  onIncludeSubCasesChange?: (value: boolean) => void
  members?: WorkspaceAssignee[]
  /** Assignees present on loaded cases but absent from the active assignable list (e.g. deactivated users). */
  fallbackAssignees?: WorkspaceAssignee[]
  tags?: CaseTagRead[]
  dropdownDefinitions?: CaseDropdownDefinitionRead[]
  fieldDefinitions?: CaseFieldReadMinimal[]
  durationDefinitions?: CaseDurationDefinitionRead[]
  visibleColumnIds?: string[]
  onToggleColumn?: (columnId: string) => void
  layout?: CaseListLayout
  onLayoutChange?: (layout: CaseListLayout) => void
  dropdownFilters: Record<string, DropdownFilterState>
  onDropdownFilterChange: (ref: string, values: string[]) => void
  onDropdownModeChange: (ref: string, mode: FilterMode) => void
  onDropdownSortDirectionChange: (ref: string, direction: SortDirection) => void
  // Selection props
  totalCaseCount?: number
  displayCaseCount?: number | null
  /** displayCaseCount is the server's count cap; more cases match. */
  isDisplayCaseCountCapped?: boolean
  isCountsError?: boolean
  selectedCount?: number
  onSelectAll?: () => void
  onDeselectAll?: () => void
  /** Saved-view controls, when the page supports views. */
  viewBar?: CasesViewBar
}

/** The saved-view controls the cases page places in the header. */
export interface CasesViewBar {
  /** The inline form for naming a view, shown under the search row. */
  panel?: ReactNode
  /** Read-only view conditions, shown with the filter chips. */
  chips?: ReactNode
  /** Clear, reset, and save buttons at the end of the filter row. */
  renderActions: (state: {
    hasFilters: boolean
    clearFilters: () => void
  }) => ReactNode
}

/** Case search, visible scope, and the current view's filter controls. */
export function CasesHeader({
  searchQuery,
  searchMode = "full_text",
  onSearchModeChange,
  appliedSearchQuery,
  effectiveHierarchy,
  isSearchPending,
  onSearchChange,
  sortBy,
  onSortByChange,
  statusFilter,
  onStatusChange,
  statusMode,
  onStatusModeChange,
  priorityFilter,
  onPriorityChange,
  priorityMode,
  onPriorityModeChange,
  prioritySortDirection,
  onPrioritySortDirectionChange,
  severityFilter,
  onSeverityChange,
  severityMode,
  onSeverityModeChange,
  severitySortDirection,
  onSeveritySortDirectionChange,
  verdictFilter,
  onVerdictChange,
  needsReviewVerdicts,
  assigneeFilter,
  onAssigneeChange,
  assigneeMode,
  onAssigneeModeChange,
  assigneeSortDirection,
  onAssigneeSortDirectionChange,
  tagFilter,
  onTagChange,
  tagMode,
  onTagModeChange,
  tagSortDirection,
  onTagSortDirectionChange,
  updatedAfter,
  onUpdatedAfterChange,
  createdAfter,
  onCreatedAfterChange,
  createdTimeOfDay = null,
  onCreatedTimeOfDayChange,
  includeSubCases = false,
  onIncludeSubCasesChange,
  members,
  fallbackAssignees,
  tags,
  dropdownDefinitions,
  fieldDefinitions,
  durationDefinitions,
  visibleColumnIds,
  onToggleColumn,
  layout,
  onLayoutChange,
  dropdownFilters,
  onDropdownFilterChange,
  onDropdownModeChange,
  onDropdownSortDirectionChange,
  totalCaseCount = 0,
  displayCaseCount = null,
  isDisplayCaseCountCapped = false,
  isCountsError = false,
  selectedCount = 0,
  onSelectAll,
  onDeselectAll,
  viewBar,
}: CasesHeaderProps) {
  const statusOptions = useMemo<FilterOption<CaseStatus>[]>(() => {
    return Object.values(STATUSES).map((status) => ({
      value: status.value,
      label: status.label,
      icon: status.icon,
      iconClassName: getCategoryTextClass(status.color),
    }))
  }, [])

  const priorityOptions = useMemo<FilterOption<CasePriority>[]>(() => {
    return Object.values(PRIORITIES).map((priority) => ({
      value: priority.value,
      label: priority.label,
      icon: priority.icon,
      iconClassName: getCategoryTextClass(priority.color),
    }))
  }, [])

  const severityOptions = useMemo<FilterOption<CaseSeverity>[]>(() => {
    return Object.values(SEVERITIES).map((severity) => ({
      value: severity.value,
      label: severity.label,
      icon: severity.icon,
      iconClassName: getCategoryTextClass(severity.color),
    }))
  }, [])

  const verdictOptions = useMemo<FilterOption<CaseVerdict>[]>(() => {
    return Object.values(VERDICTS).map((verdict) => ({
      value: verdict.value,
      label: verdict.label,
      icon: verdict.icon,
      iconClassName: getCategoryTextClass(verdict.color),
    }))
  }, [])

  const assigneeOptions = useMemo<FilterOption<string>[]>(() => {
    const workspaceMembers = members?.map((member) => {
      const initials = member.email[0].toUpperCase()

      return {
        value: member.user_id,
        label: member.email,
        renderIcon: () => (
          <Avatar className="size-5">
            <AvatarFallback className="text-[10px] font-medium">
              {initials}
            </AvatarFallback>
          </Avatar>
        ),
      }
    })

    return [
      {
        value: CURRENT_USER,
        label: "Me",
        renderIcon: () => (
          <div className="flex size-5 items-center justify-center">
            <UserIcon className="size-3 text-muted-foreground" />
          </div>
        ),
      },
      {
        value: UNASSIGNED,
        label: "Unassigned",
        renderIcon: () => (
          <div className="flex size-5 items-center justify-center">
            <CircleSlashIcon className="size-3 text-muted-foreground/50" />
          </div>
        ),
      },
      ...(workspaceMembers ?? []).sort((a, b) =>
        a.label.localeCompare(b.label)
      ),
    ]
  }, [members])

  const assigneeChipOptions = useMemo<FilterOption<string>[]>(() => {
    if (!fallbackAssignees?.length || assigneeFilter.length === 0) {
      return assigneeOptions
    }
    const existingIds = new Set(assigneeOptions.map((option) => option.value))
    const selectedIds = new Set(assigneeFilter)
    const extras: FilterOption<string>[] = []
    for (const member of fallbackAssignees) {
      if (!selectedIds.has(member.user_id) || existingIds.has(member.user_id)) {
        continue
      }
      const initials = member.email[0].toUpperCase()
      extras.push({
        value: member.user_id,
        label: member.email,
        renderIcon: () => (
          <Avatar className="size-5">
            <AvatarFallback className="text-[10px] font-medium">
              {initials}
            </AvatarFallback>
          </Avatar>
        ),
      })
    }
    if (extras.length === 0) {
      return assigneeOptions
    }
    return [...assigneeOptions, ...extras]
  }, [assigneeFilter, assigneeOptions, fallbackAssignees])

  const tagOptions = useMemo<FilterOption<string>[]>(() => {
    return (
      tags
        ?.map((tag) => ({
          value: tag.ref,
          label: tag.name,
          renderIcon: () => (
            <div
              className="size-2 shrink-0 rounded-full"
              style={{ backgroundColor: tag.color || undefined }}
            />
          ),
        }))
        .sort((a, b) => a.label.localeCompare(b.label)) ?? []
    )
  }, [tags])

  const hasDropdownFilters = Object.values(dropdownFilters).some(
    (s) => s.values.length > 0
  )
  const hasDefaultCreatedAfter =
    createdAfter.type === "preset" &&
    createdAfter.value === DEFAULT_CREATED_PRESET

  const countNoun = displayCaseCount === 1 ? "case" : "cases"
  const includesSubCases = effectiveHierarchy === "all"

  const hasFilters =
    searchQuery.trim().length > 0 ||
    !isDefaultCaseSort(sortBy) ||
    statusFilter.length > 0 ||
    priorityFilter.length > 0 ||
    severityFilter.length > 0 ||
    verdictFilter.length > 0 ||
    assigneeFilter.length > 0 ||
    tagFilter.length > 0 ||
    hasDropdownFilters ||
    isDateFilterActive(updatedAfter) ||
    (isDateFilterActive(createdAfter) && !hasDefaultCreatedAfter) ||
    createdTimeOfDay !== null ||
    (includeSubCases && onIncludeSubCasesChange !== undefined)

  const handleReset = () => {
    onSearchChange("")
    onSearchModeChange?.("full_text")
    onStatusChange([])
    onStatusModeChange("include")
    onPriorityChange([])
    onPriorityModeChange("include")
    onPrioritySortDirectionChange?.(null)
    onSeverityChange([])
    onSeverityModeChange("include")
    onSeveritySortDirectionChange?.(null)
    onVerdictChange([])
    onAssigneeChange([])
    onAssigneeModeChange("include")
    onAssigneeSortDirectionChange?.(null)
    onTagChange([])
    onTagModeChange("include")
    onTagSortDirectionChange?.(null)
    // Reset dropdown filters
    const refs = new Set([
      ...(dropdownDefinitions?.map((d) => d.ref) ?? []),
      ...Object.keys(dropdownFilters),
    ])
    for (const ref of refs) {
      onDropdownFilterChange(ref, [])
      onDropdownModeChange(ref, "include")
      onDropdownSortDirectionChange(ref, null)
    }
    onUpdatedAfterChange({ type: "preset", value: null })
    onCreatedAfterChange({
      type: "preset",
      value: DEFAULT_CREATED_PRESET,
    })
    onCreatedTimeOfDayChange?.(null)
    onIncludeSubCasesChange?.(false)
    onSortByChange(
      onSearchModeChange
        ? { field: "relevance", direction: "desc" }
        : DEFAULT_CASE_SORT
    )
  }

  const filterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "status",
      label: "Status",
      icon: <SignalIcon className="size-3.5 text-muted-foreground" />,
      options: statusOptions,
      value: statusFilter,
      onChange: (value) => onStatusChange(value as CaseStatus[]),
    },
    {
      kind: "multi",
      key: "priority",
      label: "Priority",
      icon: <SignalHighIcon className="size-3.5 text-muted-foreground" />,
      options: priorityOptions,
      value: priorityFilter,
      onChange: (value) => onPriorityChange(value as CasePriority[]),
    },
    {
      kind: "multi",
      key: "severity",
      label: "Severity",
      icon: <ShieldAlertIcon className="size-3.5 text-muted-foreground" />,
      options: severityOptions,
      value: severityFilter,
      onChange: (value) => onSeverityChange(value as CaseSeverity[]),
    },
    {
      kind: "multi",
      key: "verdict",
      label: "Verdict",
      icon: <ScaleIcon className="size-3.5 text-muted-foreground" />,
      options: verdictOptions,
      value: verdictFilter,
      onChange: (value) => onVerdictChange(toVerdicts(value)),
    },
    {
      kind: "multi",
      key: "assignee",
      label: "Assignee",
      icon: <UserIcon className="size-3.5 text-muted-foreground" />,
      options: assigneeOptions,
      value: assigneeFilter,
      onChange: onAssigneeChange,
    },
    {
      kind: "multi",
      key: "tags",
      label: "Tags",
      icon: <TagIcon className="size-3.5 text-muted-foreground" />,
      options: tagOptions,
      value: tagFilter,
      onChange: onTagChange,
    },
    ...(dropdownDefinitions ?? []).map(
      (definition): CaseFilterProperty => ({
        kind: "multi",
        key: `dropdown:${definition.ref}`,
        label: definition.name,
        icon: <DropdownDefinitionIcon definition={definition} />,
        options: getDropdownFilterOptions(definition),
        value: dropdownFilters[definition.ref]?.values ?? [],
        onChange: (values) => onDropdownFilterChange(definition.ref, values),
      })
    ),
    {
      kind: "date",
      key: "updated",
      label: "Updated",
      icon: <ClockIcon className="size-3.5 text-muted-foreground" />,
      value: updatedAfter,
      onChange: onUpdatedAfterChange,
    },
    {
      kind: "date",
      key: "created",
      label: "Created",
      icon: <CalendarIcon className="size-3.5 text-muted-foreground" />,
      value: createdAfter,
      onChange: onCreatedAfterChange,
    },
    ...(onCreatedTimeOfDayChange
      ? [
          {
            kind: "custom" as const,
            key: "created_time_of_day",
            label: "Time of day",
            icon: <ClockIcon className="size-3.5 text-muted-foreground" />,
            render: (onDone: () => void) => (
              <TimeOfDayFilterOptions
                value={createdTimeOfDay}
                onChange={onCreatedTimeOfDayChange}
                onDone={onDone}
              />
            ),
          },
        ]
      : []),
  ]

  const hasFilterChips =
    statusFilter.length > 0 ||
    priorityFilter.length > 0 ||
    severityFilter.length > 0 ||
    verdictFilter.length > 0 ||
    assigneeFilter.length > 0 ||
    tagFilter.length > 0 ||
    hasDropdownFilters ||
    isDateFilterActive(updatedAfter) ||
    isDateFilterActive(createdAfter) ||
    createdTimeOfDay !== null

  return (
    <div className="shrink-0 border-b">
      {/* Row 1: Search */}
      <header className="flex h-10 items-center gap-3 border-b pl-3 pr-4">
        <ListHeaderSearch
          aria-label="Search cases"
          aria-describedby="case-search-scope"
          placeholder={
            searchMode === "literal"
              ? "Search exact characters..."
              : "Search cases by title, description, or ID..."
          }
          value={searchQuery}
          onChange={(e) => onSearchChange(e.target.value)}
        />

        <div className="ml-auto flex shrink-0 items-center gap-2">
          <span className="text-xs tabular-nums text-muted-foreground">
            {formatCaseCount(
              displayCaseCount ?? totalCaseCount,
              isDisplayCaseCountCapped && displayCaseCount !== null
            )}{" "}
            {displayCaseCount === null ? "loaded" : countNoun}
          </span>
          {onSearchModeChange && (
            <CaseSearchModeToggle
              value={searchMode}
              onChange={onSearchModeChange}
            />
          )}
          {((onToggleColumn && visibleColumnIds) ||
            onIncludeSubCasesChange ||
            onLayoutChange) && (
            <CaseColumnPicker
              dropdownDefinitions={dropdownDefinitions}
              fieldDefinitions={fieldDefinitions}
              durationDefinitions={durationDefinitions}
              visibleColumnIds={visibleColumnIds}
              onToggle={onToggleColumn}
              includesSubCases={includesSubCases}
              hierarchyDisabled={Boolean(appliedSearchQuery)}
              onIncludeSubCasesChange={onIncludeSubCasesChange}
              layout={layout}
              onLayoutChange={onLayoutChange}
            />
          )}
        </div>
      </header>

      {viewBar?.panel}

      <p id="case-search-scope" role="status" className="sr-only">
        {[
          isSearchPending && "Updating search…",
          isCountsError && "Case count unavailable",
        ]
          .filter(Boolean)
          .join(" · ")}
      </p>

      {/* Row 2: Applied filters, sort, and view actions */}
      <div className="flex items-start gap-2 py-2 pl-3 pr-4">
        {/* Select all keeps the accordion chevron column (w-7) so it stays
            aligned with case rows while the filters wrap beside it. */}
        {totalCaseCount > 0 ? (
          <button
            type="button"
            onClick={
              selectedCount === totalCaseCount ? onDeselectAll : onSelectAll
            }
            className="flex h-6 w-7 shrink-0 items-center justify-center"
            aria-label={
              selectedCount === totalCaseCount ? "Deselect all" : "Select all"
            }
            title={
              selectedCount === totalCaseCount ? "Deselect all" : "Select all"
            }
          >
            <div
              className={cn(
                "flex size-4 shrink-0 items-center justify-center rounded-sm border transition-colors",
                selectedCount === totalCaseCount
                  ? "border-primary bg-primary text-primary-foreground"
                  : "border-muted-foreground/40 bg-transparent"
              )}
            >
              {selectedCount === totalCaseCount && (
                <Check className="size-3" aria-hidden />
              )}
            </div>
          </button>
        ) : (
          <div className="h-6 w-7 shrink-0" aria-hidden />
        )}

        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Current view filters</legend>
          {needsReviewVerdicts && needsReviewVerdicts.length > 0 && (
            <NeedsReviewPreset
              verdicts={needsReviewVerdicts}
              value={verdictFilter}
              onChange={onVerdictChange}
            />
          )}
          {statusFilter.length > 0 && (
            <CaseMultiFilterChip
              key="status"
              label="Status"
              noun="statuses"
              icon={<SignalIcon className="size-3.5 text-muted-foreground" />}
              options={statusOptions}
              value={statusFilter}
              onChange={(value) => onStatusChange(value as CaseStatus[])}
              mode={statusMode}
              onModeChange={onStatusModeChange}
            />
          )}
          {priorityFilter.length > 0 && (
            <CaseMultiFilterChip
              key="priority"
              label="Priority"
              noun="priorities"
              icon={
                <SignalHighIcon className="size-3.5 text-muted-foreground" />
              }
              options={priorityOptions}
              value={priorityFilter}
              onChange={(value) => onPriorityChange(value as CasePriority[])}
              mode={priorityMode}
              onModeChange={onPriorityModeChange}
            />
          )}
          {severityFilter.length > 0 && (
            <CaseMultiFilterChip
              key="severity"
              label="Severity"
              noun="severities"
              icon={
                <ShieldAlertIcon className="size-3.5 text-muted-foreground" />
              }
              options={severityOptions}
              value={severityFilter}
              onChange={(value) => onSeverityChange(value as CaseSeverity[])}
              mode={severityMode}
              onModeChange={onSeverityModeChange}
            />
          )}
          {verdictFilter.length > 0 && (
            <CaseMultiFilterChip
              key="verdict"
              label="Verdict"
              noun="verdicts"
              icon={<ScaleIcon className="size-3.5 text-muted-foreground" />}
              options={verdictOptions}
              value={verdictFilter}
              onChange={(value) => onVerdictChange(toVerdicts(value))}
              mode="include"
              onModeChange={noMode}
              allowExclude={false}
            />
          )}
          {assigneeFilter.length > 0 && (
            <CaseMultiFilterChip
              key="assignee"
              label="Assignee"
              noun="assignees"
              icon={<UserIcon className="size-3.5 text-muted-foreground" />}
              options={assigneeChipOptions}
              value={assigneeFilter}
              onChange={onAssigneeChange}
              mode={assigneeMode}
              onModeChange={onAssigneeModeChange}
              emptyMessage="No matching assignees."
            />
          )}
          {tagFilter.length > 0 && (
            <CaseMultiFilterChip
              key="tags"
              label="Tags"
              noun="tags"
              icon={<TagIcon className="size-3.5 text-muted-foreground" />}
              options={tagOptions}
              value={tagFilter}
              onChange={onTagChange}
              mode={tagMode}
              onModeChange={onTagModeChange}
              emptyMessage="No matching tags."
            />
          )}

          {dropdownDefinitions
            ?.filter((def) => isDropdownFilterActive(dropdownFilters[def.ref]))
            .map((def) => {
              const state = dropdownFilters[def.ref]
              return (
                <CaseMultiFilterChip
                  key={`dropdown:${def.id}`}
                  label={def.name}
                  noun="options"
                  icon={<DropdownDefinitionIcon definition={def} />}
                  options={getDropdownFilterOptions(def)}
                  value={state.values}
                  onChange={(values) => onDropdownFilterChange(def.ref, values)}
                  mode={state.mode}
                  onModeChange={(mode) => onDropdownModeChange(def.ref, mode)}
                />
              )
            })}

          {dropdownDefinitions &&
            Object.entries(dropdownFilters)
              .filter(
                ([ref, state]) =>
                  state.values.length > 0 &&
                  !dropdownDefinitions.some(
                    (definition) => definition.ref === ref
                  )
              )
              .map(([ref, state]) => (
                <Button
                  key={ref}
                  variant="outline"
                  size="sm"
                  className="h-6 text-xs"
                  onClick={() => onDropdownFilterChange(ref, [])}
                >
                  Unavailable dropdown {ref}: {state.values.join(", ")} ×
                </Button>
              ))}

          {isDateFilterActive(updatedAfter) && (
            <CaseDateFilterChip
              key="updated"
              label="Updated"
              icon={<ClockIcon className="size-3.5 text-muted-foreground" />}
              value={updatedAfter}
              onChange={onUpdatedAfterChange}
              onRemove={() =>
                onUpdatedAfterChange({ type: "preset", value: null })
              }
            />
          )}
          {isDateFilterActive(createdAfter) && (
            <CaseDateFilterChip
              key="created"
              label="Created"
              icon={<CalendarIcon className="size-3.5 text-muted-foreground" />}
              value={createdAfter}
              onChange={onCreatedAfterChange}
              onRemove={() =>
                onCreatedAfterChange({ type: "preset", value: null })
              }
            />
          )}
          {createdTimeOfDay && onCreatedTimeOfDayChange && (
            <CaseTimeOfDayFilterChip
              key="created_time_of_day"
              label="Time of day"
              icon={<ClockIcon className="size-3.5 text-muted-foreground" />}
              value={createdTimeOfDay}
              onChange={onCreatedTimeOfDayChange}
              onRemove={() => onCreatedTimeOfDayChange(null)}
            />
          )}

          {viewBar?.chips}

          <CaseAddFilterMenu
            properties={filterProperties}
            showLabel={!hasFilterChips}
          />
        </fieldset>

        <div className="flex shrink-0 items-center gap-1.5">
          <CaseSortSelect
            value={sortBy}
            onChange={onSortByChange}
            allowRelevance={
              searchMode === "full_text" && Boolean(appliedSearchQuery)
            }
          />
          {viewBar
            ? viewBar.renderActions({ hasFilters, clearFilters: handleReset })
            : hasFilters && <CaseClearFiltersButton onClick={handleReset} />}
        </div>
      </div>
    </div>
  )
}
