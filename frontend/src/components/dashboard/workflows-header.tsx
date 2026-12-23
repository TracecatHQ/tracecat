"use client"

import {
  CalendarClockIcon,
  CalendarIcon,
  Clock3,
  HistoryIcon,
  TagIcon,
  TypeIcon,
  WebhookIcon,
  ZapIcon,
} from "lucide-react"
import type { CaseEventType, TagRead } from "@/client"
import { CASE_EVENT_SUGGESTIONS } from "@/components/builder/panel/case-event-suggestions"
import {
  CaseAddFilterMenu,
  type CaseFilterProperty,
  CaseMultiFilterChip,
} from "@/components/cases/case-filter-chips"
import {
  FilterResetButton,
  ListCount,
  ListLimitSelect,
  ListPagination,
  ListViewSelect,
} from "@/components/dashboard/list-controls"
import {
  createEmptyMultiFilter,
  isMultiFilterActive,
  type MultiFilterState,
} from "@/components/filters/multi-filter"
import { ListHeaderSearch } from "@/components/list-header-search"
import {
  type ListSortDirection,
  type ListSortFieldOption,
  ListSortSelect,
  type ListSortValue,
} from "@/components/list-sort-select"
import {
  PageFilterBar,
  type PageFilterBarProps,
  PageToolbar,
} from "@/components/page-toolbar"

export type WorkflowsViewMode = "folders" | "list"

export type WorkflowsSortField =
  | "updated_at"
  | "created_at"
  | "name"
  | "version"

export type WorkflowsSortDirection = ListSortDirection

export type WorkflowsSortValue = ListSortValue<WorkflowsSortField>

export type WorkflowWebhookFilterValue = "enabled" | "disabled"
export type WorkflowScheduleFilterValue =
  | "never"
  | "within_minutes"
  | "within_hours"
  | "within_days"
  | "within_week"
  | "more_than_week"

export const DEFAULT_WORKFLOW_SORT: WorkflowsSortValue = {
  field: "updated_at",
  direction: "desc",
}

const SORT_FIELD_OPTIONS: Array<ListSortFieldOption<WorkflowsSortField>> = [
  { value: "updated_at", label: "Updated", icon: Clock3 },
  { value: "created_at", label: "Created", icon: CalendarIcon },
  { value: "name", label: "Name", icon: TypeIcon },
  { value: "version", label: "Version", icon: HistoryIcon },
]

const WEBHOOK_FILTER_OPTIONS: Array<{
  value: WorkflowWebhookFilterValue
  label: string
}> = [
  { value: "enabled", label: "Enabled" },
  { value: "disabled", label: "Disabled" },
]

const SCHEDULE_FILTER_OPTIONS: Array<{
  value: WorkflowScheduleFilterValue
  label: string
}> = [
  { value: "never", label: "Never" },
  { value: "within_minutes", label: "Within minutes" },
  { value: "within_hours", label: "Within hours" },
  { value: "within_days", label: "Within days" },
  { value: "within_week", label: "Within a week" },
  { value: "more_than_week", label: "More than a week" },
]

const CASE_TRIGGER_VALUES: ReadonlySet<string> = new Set(
  CASE_EVENT_SUGGESTIONS.map((item) => item.value)
)

const CASE_TRIGGER_FILTER_OPTIONS: Array<{
  value: string
  label: string
}> = CASE_EVENT_SUGGESTIONS.map(({ value, label }) => ({
  value,
  label,
}))

function isWebhookFilterValue(
  value: string
): value is WorkflowWebhookFilterValue {
  return value === "enabled" || value === "disabled"
}

function isScheduleFilterValue(
  value: string
): value is WorkflowScheduleFilterValue {
  return SCHEDULE_FILTER_OPTIONS.some((option) => option.value === value)
}

function isCaseEventType(value: string): value is CaseEventType {
  return CASE_TRIGGER_VALUES.has(value)
}

function isDefaultSort(value: WorkflowsSortValue): boolean {
  return (
    value.field === DEFAULT_WORKFLOW_SORT.field &&
    value.direction === DEFAULT_WORKFLOW_SORT.direction
  )
}

interface WorkflowsHeaderProps {
  selection?: PageFilterBarProps["selection"]
  searchQuery: string
  onSearchChange: (query: string) => void
  view: WorkflowsViewMode
  onViewChange: (view: WorkflowsViewMode) => void
  tags?: TagRead[]
  tagFilter: MultiFilterState<string>
  onTagChange: (value: MultiFilterState<string>) => void
  webhookFilter: MultiFilterState<WorkflowWebhookFilterValue>
  onWebhookFilterChange: (
    value: MultiFilterState<WorkflowWebhookFilterValue>
  ) => void
  scheduleFilter: MultiFilterState<WorkflowScheduleFilterValue>
  onScheduleFilterChange: (
    value: MultiFilterState<WorkflowScheduleFilterValue>
  ) => void
  showCaseTriggerFilter: boolean
  caseTriggerFilter: MultiFilterState<CaseEventType>
  onCaseTriggerFilterChange: (value: MultiFilterState<CaseEventType>) => void
  sortBy: WorkflowsSortValue
  onSortByChange: (value: WorkflowsSortValue) => void
  totalCount: number
  countLabel: string
  limit: number
  onLimitChange: (limit: number) => void
  hasPreviousPage: boolean
  hasNextPage: boolean
  onPreviousPage: () => void
  onNextPage: () => void
  isPaginationLoading?: boolean
}

/**
 * The workflows list's bands: search, count, pagination and limit on the top
 * row, then view, Case-style filters (`+` / `not`), sort and clear.
 */
export function WorkflowsHeader({
  selection,
  searchQuery,
  onSearchChange,
  view,
  onViewChange,
  tags,
  tagFilter,
  onTagChange,
  webhookFilter,
  onWebhookFilterChange,
  scheduleFilter,
  onScheduleFilterChange,
  showCaseTriggerFilter,
  caseTriggerFilter,
  onCaseTriggerFilterChange,
  sortBy,
  onSortByChange,
  totalCount,
  countLabel,
  limit,
  onLimitChange,
  hasPreviousPage,
  hasNextPage,
  onPreviousPage,
  onNextPage,
  isPaginationLoading = false,
}: WorkflowsHeaderProps) {
  const tagOptions = (tags ?? []).map((tag) => ({
    value: tag.ref,
    label: tag.name,
  }))

  const hasFilterChips =
    isMultiFilterActive(tagFilter) ||
    isMultiFilterActive(webhookFilter) ||
    isMultiFilterActive(scheduleFilter) ||
    (showCaseTriggerFilter && isMultiFilterActive(caseTriggerFilter))

  const hasFilters =
    searchQuery.trim().length > 0 || hasFilterChips || !isDefaultSort(sortBy)

  const handleReset = () => {
    onSearchChange("")
    onTagChange(createEmptyMultiFilter())
    onWebhookFilterChange(createEmptyMultiFilter())
    onScheduleFilterChange(createEmptyMultiFilter())
    onCaseTriggerFilterChange(createEmptyMultiFilter())
    onSortByChange(DEFAULT_WORKFLOW_SORT)
  }

  const filterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "tag",
      label: "Tag",
      icon: <TagIcon className="size-3.5 text-muted-foreground" />,
      options: tagOptions,
      value: tagFilter.values,
      onChange: (values) =>
        onTagChange({
          values,
          mode: values.length === 0 ? "include" : tagFilter.mode,
        }),
    },
    {
      kind: "multi",
      key: "webhook",
      label: "Webhook",
      icon: <WebhookIcon className="size-3.5 text-muted-foreground" />,
      options: WEBHOOK_FILTER_OPTIONS,
      value: webhookFilter.values,
      onChange: (values) =>
        onWebhookFilterChange({
          values: values.filter(isWebhookFilterValue),
          mode: values.length === 0 ? "include" : webhookFilter.mode,
        }),
    },
    {
      kind: "multi",
      key: "schedule",
      label: "Schedules",
      icon: <CalendarClockIcon className="size-3.5 text-muted-foreground" />,
      options: SCHEDULE_FILTER_OPTIONS,
      value: scheduleFilter.values,
      onChange: (values) =>
        onScheduleFilterChange({
          values: values.filter(isScheduleFilterValue),
          mode: values.length === 0 ? "include" : scheduleFilter.mode,
        }),
    },
    ...(showCaseTriggerFilter
      ? [
          {
            kind: "multi" as const,
            key: "case_trigger",
            label: "Case triggers",
            icon: <ZapIcon className="size-3.5 text-muted-foreground" />,
            options: CASE_TRIGGER_FILTER_OPTIONS,
            value: caseTriggerFilter.values,
            onChange: (values: string[]) =>
              onCaseTriggerFilterChange({
                values: values.filter(isCaseEventType),
                mode: values.length === 0 ? "include" : caseTriggerFilter.mode,
              }),
          },
        ]
      : []),
  ]

  return (
    <>
      <PageToolbar
        actions={
          <>
            <ListCount count={totalCount} label={countLabel} />
            <ListPagination
              hasPreviousPage={hasPreviousPage}
              hasNextPage={hasNextPage}
              onPreviousPage={onPreviousPage}
              onNextPage={onNextPage}
              isLoading={isPaginationLoading}
            />
            <ListLimitSelect
              value={limit}
              onChange={onLimitChange}
              disabled={isPaginationLoading}
            />
          </>
        }
      >
        <ListHeaderSearch
          placeholder="Search workflows..."
          value={searchQuery}
          onChange={(e) => onSearchChange(e.target.value)}
        />
      </PageToolbar>

      <PageFilterBar
        selection={selection}
        className="flex-nowrap items-start"
        trailing={
          <>
            <ListSortSelect
              value={sortBy}
              onChange={onSortByChange}
              options={SORT_FIELD_OPTIONS}
            />
            {hasFilters ? <FilterResetButton onReset={handleReset} /> : null}
          </>
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Workflow filters</legend>
          <ListViewSelect value={view} onChange={onViewChange} />
          {isMultiFilterActive(tagFilter) ? (
            <CaseMultiFilterChip
              label="Tag"
              noun="tag"
              icon={<TagIcon className="size-3.5 text-muted-foreground" />}
              options={tagOptions}
              value={tagFilter.values}
              onChange={(values) =>
                onTagChange({
                  values,
                  mode: values.length === 0 ? "include" : tagFilter.mode,
                })
              }
              mode={tagFilter.mode}
              onModeChange={(mode) => onTagChange({ ...tagFilter, mode })}
            />
          ) : null}
          {isMultiFilterActive(webhookFilter) ? (
            <CaseMultiFilterChip
              label="Webhook"
              noun="webhook"
              icon={<WebhookIcon className="size-3.5 text-muted-foreground" />}
              options={WEBHOOK_FILTER_OPTIONS}
              value={webhookFilter.values}
              onChange={(values) =>
                onWebhookFilterChange({
                  values: values.filter(isWebhookFilterValue),
                  mode: values.length === 0 ? "include" : webhookFilter.mode,
                })
              }
              mode={webhookFilter.mode}
              onModeChange={(mode) =>
                onWebhookFilterChange({ ...webhookFilter, mode })
              }
            />
          ) : null}
          {isMultiFilterActive(scheduleFilter) ? (
            <CaseMultiFilterChip
              label="Schedules"
              noun="schedule"
              icon={
                <CalendarClockIcon className="size-3.5 text-muted-foreground" />
              }
              options={SCHEDULE_FILTER_OPTIONS}
              value={scheduleFilter.values}
              onChange={(values) =>
                onScheduleFilterChange({
                  values: values.filter(isScheduleFilterValue),
                  mode: values.length === 0 ? "include" : scheduleFilter.mode,
                })
              }
              mode={scheduleFilter.mode}
              onModeChange={(mode) =>
                onScheduleFilterChange({ ...scheduleFilter, mode })
              }
            />
          ) : null}
          {showCaseTriggerFilter && isMultiFilterActive(caseTriggerFilter) ? (
            <CaseMultiFilterChip
              label="Case triggers"
              noun="case trigger"
              icon={<ZapIcon className="size-3.5 text-muted-foreground" />}
              options={CASE_TRIGGER_FILTER_OPTIONS}
              value={caseTriggerFilter.values}
              onChange={(values) =>
                onCaseTriggerFilterChange({
                  values: values.filter(isCaseEventType),
                  mode:
                    values.length === 0 ? "include" : caseTriggerFilter.mode,
                })
              }
              mode={caseTriggerFilter.mode}
              onModeChange={(mode) =>
                onCaseTriggerFilterChange({ ...caseTriggerFilter, mode })
              }
            />
          ) : null}
          <CaseAddFilterMenu
            properties={filterProperties}
            showLabel={!hasFilterChips}
          />
        </fieldset>
      </PageFilterBar>
    </>
  )
}
