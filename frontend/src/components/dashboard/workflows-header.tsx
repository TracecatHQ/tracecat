"use client"

import {
  CalendarClockIcon,
  CalendarIcon,
  ChevronDown,
  Clock3,
  FlagTriangleRight,
  FolderIcon,
  HistoryIcon,
  ListIcon,
  TagIcon,
  TypeIcon,
  WebhookIcon,
} from "lucide-react"
import { useMemo, useState } from "react"
import type { CaseEventType, TagRead } from "@/client"
import {
  CASE_EVENT_SUGGESTIONS,
  getCaseEventLabel,
} from "@/components/builder/panel/case-event-suggestions"
import {
  FilterResetButton,
  IconFilterSelect,
  type IconFilterSelectOption,
  ListCount,
  ListLimitSelect,
  ListPagination,
} from "@/components/dashboard/list-controls"
import { ListHeaderSearch } from "@/components/list-header-search"
import {
  type ListSortDirection,
  type ListSortFieldOption,
  ListSortSelect,
  type ListSortValue,
} from "@/components/list-sort-select"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
import { CheckIndicator } from "@/components/ui/check-indicator"
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command"
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover"
import { cn } from "@/lib/utils"

export type WorkflowsViewMode = "list" | "folders"
export type WorkflowsSortField =
  | "updated_at"
  | "created_at"
  | "name"
  | "version"
export type WorkflowsSortDirection = ListSortDirection

export type WorkflowsSortValue = ListSortValue<WorkflowsSortField>

export type WorkflowWebhookFilterValue = "all" | "enabled" | "disabled"
export type WorkflowScheduleFilterValue =
  | "all"
  | "never"
  | "within_minutes"
  | "within_hours"
  | "within_days"
  | "within_week"
  | "more_than_week"
export type WorkflowCaseTriggerFilterValue = CaseEventType[]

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

const VIEW_OPTIONS: Array<IconFilterSelectOption<WorkflowsViewMode>> = [
  { value: "list", label: "List" },
  { value: "folders", label: "Folders" },
]

const WEBHOOK_FILTER_OPTIONS: Array<
  IconFilterSelectOption<WorkflowWebhookFilterValue>
> = [
  { value: "all", label: "All" },
  { value: "enabled", label: "Enabled" },
  { value: "disabled", label: "Disabled" },
]

const SCHEDULE_FILTER_OPTIONS: Array<
  IconFilterSelectOption<WorkflowScheduleFilterValue>
> = [
  { value: "all", label: "All" },
  { value: "never", label: "Never" },
  { value: "within_minutes", label: "Within minutes" },
  { value: "within_hours", label: "Within hours" },
  { value: "within_days", label: "Within days" },
  { value: "within_week", label: "Within a week" },
  { value: "more_than_week", label: "More than a week" },
]

const CASE_TRIGGER_FILTER_OPTIONS: Array<
  IconFilterSelectOption<CaseEventType>
> = [
  ...CASE_EVENT_SUGGESTIONS.map(({ value }) => {
    const eventType = value as CaseEventType
    return {
      value: eventType,
      label: getCaseEventLabel(eventType),
    }
  }),
]

function isDefaultSort(value: WorkflowsSortValue): boolean {
  return (
    value.field === DEFAULT_WORKFLOW_SORT.field &&
    value.direction === DEFAULT_WORKFLOW_SORT.direction
  )
}

interface TagFilterSelectProps {
  value: string[]
  options: TagRead[]
  onChange: (next: string[]) => void
  onOpenChange?: (open: boolean) => void
}

function TagFilterSelect({
  value,
  options,
  onChange,
  onOpenChange,
}: TagFilterSelectProps) {
  const [open, setOpen] = useState(false)
  const valueSet = useMemo(() => new Set(value), [value])

  return (
    <Popover
      open={open}
      onOpenChange={(nextOpen) => {
        setOpen(nextOpen)
        onOpenChange?.(nextOpen)
      }}
    >
      <PopoverTrigger asChild>
        <button
          type="button"
          className={cn(
            "flex h-6 items-center gap-1.5 rounded-md border border-input bg-transparent px-2 text-xs font-medium transition-colors",
            "hover:bg-muted/50",
            value.length > 0 && "border-primary/50 bg-primary/5"
          )}
        >
          <TagIcon className="size-3.5 text-muted-foreground" />
          <span>Tags</span>
          {value.length > 0 && (
            <span className="ml-0.5 text-[10px] font-medium text-muted-foreground">
              {value.length}
            </span>
          )}
          <ChevronDown className="size-3 opacity-50" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        className="w-[220px] p-0 shadow-sm"
        align="start"
        sideOffset={4}
      >
        <Command>
          <CommandInput placeholder="Search tags..." className="text-xs" />
          <CommandList>
            <CommandEmpty>
              {options.length > 0 ? "No matching tags." : "No tags found."}
            </CommandEmpty>
            <CommandGroup>
              {options.map((tag) => {
                const isSelected = valueSet.has(tag.ref)
                return (
                  <CommandItem
                    key={tag.id}
                    value={`${tag.name} ${tag.ref}`}
                    onSelect={() => {
                      const nextValue = isSelected
                        ? value.filter((item) => item !== tag.ref)
                        : [...value, tag.ref]
                      onChange(nextValue)
                      setOpen(true)
                    }}
                    className="group flex items-center gap-2 text-xs"
                  >
                    <CheckIndicator checked={isSelected} />
                    <div
                      className={cn(
                        "size-2 shrink-0 rounded-full",
                        !tag.color && "bg-muted"
                      )}
                      style={{ backgroundColor: tag.color || undefined }}
                    />
                    <span className="truncate">{tag.name}</span>
                  </CommandItem>
                )
              })}
            </CommandGroup>
          </CommandList>
        </Command>
        {value.length > 0 && (
          <div className="border-t p-1">
            <button
              type="button"
              className="flex h-7 w-full items-center justify-center rounded text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
              onClick={() => onChange([])}
            >
              Clear selection
            </button>
          </div>
        )}
      </PopoverContent>
    </Popover>
  )
}

interface CaseTriggerFilterSelectProps {
  value: WorkflowCaseTriggerFilterValue
  onChange: (next: WorkflowCaseTriggerFilterValue) => void
}

function CaseTriggerFilterSelect({
  value,
  onChange,
}: CaseTriggerFilterSelectProps) {
  const [open, setOpen] = useState(false)
  const valueSet = useMemo(() => new Set(value), [value])

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          className={cn(
            "flex h-6 items-center gap-1.5 rounded-md border border-input bg-transparent px-2 text-xs font-medium transition-colors",
            "hover:bg-muted/50",
            value.length > 0 && "border-primary/50 bg-primary/5"
          )}
        >
          <FlagTriangleRight className="size-3.5 text-muted-foreground" />
          <span>Case triggers</span>
          {value.length > 0 && (
            <span className="ml-0.5 text-[10px] font-medium text-muted-foreground">
              {value.length}
            </span>
          )}
          <ChevronDown className="size-3 opacity-50" />
        </button>
      </PopoverTrigger>
      <PopoverContent
        className="w-[260px] p-0 shadow-sm"
        align="start"
        sideOffset={4}
      >
        <Command>
          <CommandInput
            placeholder="Search case events..."
            className="text-xs"
          />
          <CommandList>
            <CommandEmpty>No matching events.</CommandEmpty>
            <CommandGroup>
              {CASE_TRIGGER_FILTER_OPTIONS.map((option) => {
                const isSelected = valueSet.has(option.value)
                return (
                  <CommandItem
                    key={option.value}
                    value={option.label}
                    onSelect={() => {
                      const nextValue = isSelected
                        ? value.filter((item) => item !== option.value)
                        : [...value, option.value]
                      onChange(nextValue)
                      setOpen(true)
                    }}
                    className="group flex items-center gap-2 text-xs"
                  >
                    <CheckIndicator checked={isSelected} />
                    <span className="truncate">{option.label}</span>
                  </CommandItem>
                )
              })}
            </CommandGroup>
          </CommandList>
        </Command>
        {value.length > 0 && (
          <div className="border-t p-1">
            <button
              type="button"
              className="flex h-7 w-full items-center justify-center rounded text-xs text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
              onClick={() => onChange([])}
            >
              Clear selection
            </button>
          </div>
        )}
      </PopoverContent>
    </Popover>
  )
}

interface WorkflowsHeaderProps {
  searchQuery: string
  onSearchChange: (query: string) => void
  view: WorkflowsViewMode
  onViewChange: (view: WorkflowsViewMode) => void
  tags?: TagRead[]
  tagFilter: string[]
  onTagChange: (value: string[]) => void
  onTagFilterOpenChange?: (open: boolean) => void
  webhookFilter: WorkflowWebhookFilterValue
  onWebhookFilterChange: (value: WorkflowWebhookFilterValue) => void
  scheduleFilter: WorkflowScheduleFilterValue
  onScheduleFilterChange: (value: WorkflowScheduleFilterValue) => void
  showCaseTriggerFilter: boolean
  caseTriggerFilter: WorkflowCaseTriggerFilterValue
  onCaseTriggerFilterChange: (value: WorkflowCaseTriggerFilterValue) => void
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
 * The workflows list's bands: search, count and pagination, then the
 * filter row. The reference for every Workflows-style list page.
 */

export function WorkflowsHeader({
  searchQuery,
  onSearchChange,
  view,
  onViewChange,
  tags,
  tagFilter,
  onTagChange,
  onTagFilterOpenChange,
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
  const hasFilters =
    searchQuery.trim().length > 0 ||
    tagFilter.length > 0 ||
    webhookFilter !== "all" ||
    scheduleFilter !== "all" ||
    (showCaseTriggerFilter && caseTriggerFilter.length > 0) ||
    !isDefaultSort(sortBy)

  const handleReset = () => {
    onSearchChange("")
    onTagChange([])
    onWebhookFilterChange("all")
    onScheduleFilterChange("all")
    onCaseTriggerFilterChange([])
    onSortByChange(DEFAULT_WORKFLOW_SORT)
  }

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
        trailing={
          <ListLimitSelect
            value={limit}
            onChange={onLimitChange}
            disabled={isPaginationLoading}
          />
        }
      >
        <IconFilterSelect
          label="View"
          icon={view === "list" ? ListIcon : FolderIcon}
          value={view}
          options={VIEW_OPTIONS}
          onChange={onViewChange}
        />

        <TagFilterSelect
          value={tagFilter}
          options={tags ?? []}
          onChange={onTagChange}
          onOpenChange={onTagFilterOpenChange}
        />

        <IconFilterSelect
          label="Webhook"
          icon={WebhookIcon}
          value={webhookFilter}
          options={WEBHOOK_FILTER_OPTIONS}
          onChange={onWebhookFilterChange}
          showLabelWhenValue="all"
        />

        <IconFilterSelect
          label="Schedules"
          icon={CalendarClockIcon}
          value={scheduleFilter}
          options={SCHEDULE_FILTER_OPTIONS}
          onChange={onScheduleFilterChange}
          showLabelWhenValue="all"
        />

        {showCaseTriggerFilter && (
          <CaseTriggerFilterSelect
            value={caseTriggerFilter}
            onChange={onCaseTriggerFilterChange}
          />
        )}

        <ListSortSelect
          value={sortBy}
          onChange={onSortByChange}
          options={SORT_FIELD_OPTIONS}
        />

        {hasFilters && <FilterResetButton onReset={handleReset} />}
      </PageFilterBar>
    </>
  )
}
