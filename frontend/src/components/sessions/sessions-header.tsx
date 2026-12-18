"use client"

import {
  CalendarIcon,
  CircleDotIcon,
  ClockIcon,
  LayersIcon,
  MousePointerClickIcon,
  UserIcon,
  WorkflowIcon,
  XIcon,
} from "lucide-react"
import { type ReactNode, useMemo } from "react"
import type { AgentSessionEntity, AgentSessionStatusGroup } from "@/client"
import {
  CaseAddFilterMenu,
  CaseDateFilterChip,
  type CaseFilterProperty,
  CaseMultiFilterChip,
  isDateFilterActive,
} from "@/components/cases/case-filter-chips"
import { CaseViewHeaderPortal } from "@/components/cases/case-view-header-slot"
import type { FilterOption } from "@/components/filters/filter-multi-select"
import { ListHeaderSearch } from "@/components/list-header-search"
import {
  PageFilterBar,
  type PageFilterBarProps,
  PageToolbar,
} from "@/components/page-toolbar"
import { SESSION_STATUS_CONFIG } from "@/components/sessions/sessions-table"
import UserAvatar from "@/components/user-avatar"
import {
  ListColumnPicker,
  type ListSortOption,
  ListSortSelect,
} from "@/components/views/list-controls"
import { useAgentPresets } from "@/hooks/use-agent-presets"
import { useWorkspaceMembers } from "@/hooks/use-workspace"
import { DEFAULT_DATE_FILTER } from "@/lib/case-query"
import {
  SESSION_COLUMN_IDS,
  type SessionColumnId,
  type SessionFilters,
  type SessionOrderBy,
} from "@/lib/sessions"
import { useWorkspaceId } from "@/providers/workspace-id"

const ICON_CLASS = "size-3.5 text-muted-foreground"

const STATUS_VALUES: AgentSessionStatusGroup[] = [
  "approval_required",
  "running",
  "error",
  "completed",
]

const STATUS_OPTIONS: FilterOption<string>[] = STATUS_VALUES.map((status) => ({
  value: status,
  label: SESSION_STATUS_CONFIG[status].label,
  icon: SESSION_STATUS_CONFIG[status].icon,
  iconClassName: SESSION_STATUS_CONFIG[status].iconColor,
}))

const TYPE_OPTIONS: FilterOption<AgentSessionEntity>[] = [
  { value: "workflow", label: "Workflow" },
  { value: "case", label: "Case" },
  { value: "copilot", label: "Workspace chat" },
  { value: "external_channel", label: "Channel" },
  { value: "agent_preset", label: "Preset" },
]

const SORT_OPTIONS: ListSortOption<SessionOrderBy>[] = [
  {
    value: "updated_at",
    label: "Updated",
    icon: <ClockIcon className={ICON_CLASS} />,
  },
  {
    value: "created_at",
    label: "Created",
    icon: <CalendarIcon className={ICON_CLASS} />,
  },
]

const COLUMN_LABELS: Record<SessionColumnId, string> = {
  source: "Source",
  workflow: "Workflow",
  created_by: "Created by",
  created_at: "Created",
  updated_at: "Updated",
}

const COLUMN_ICONS: Record<SessionColumnId, ReactNode> = {
  source: <LayersIcon className={ICON_CLASS} />,
  workflow: <WorkflowIcon className={ICON_CLASS} />,
  created_by: <UserIcon className={ICON_CLASS} />,
  created_at: <CalendarIcon className={ICON_CLASS} />,
  updated_at: <ClockIcon className={ICON_CLASS} />,
}

const COLUMN_OPTIONS = SESSION_COLUMN_IDS.map((id) => ({
  id,
  label: COLUMN_LABELS[id],
  icon: COLUMN_ICONS[id],
}))

/** Whether any filter besides the case filter narrows the sessions list. */
export function hasSessionFilters(filters: SessionFilters): boolean {
  return (
    filters.searchQuery.trim() !== "" ||
    filters.statuses.length > 0 ||
    filters.entityType !== "all" ||
    filters.createdBy !== null ||
    filters.agentPresetId !== null ||
    isDateFilterActive(filters.updatedAfter) ||
    isDateFilterActive(filters.createdAfter)
  )
}

interface SessionsHeaderProps {
  selection?: PageFilterBarProps["selection"]
  filters: SessionFilters
  onFiltersChange: (patch: Partial<SessionFilters>) => void
  orderBy: SessionOrderBy
  sort: "asc" | "desc"
  onSortChange: (orderBy: SessionOrderBy, sort: "asc" | "desc") => void
  columns: SessionColumnId[]
  onToggleColumn: (column: SessionColumnId) => void
  caseId: string | null
  onClearCaseFilter: () => void
  /** Muted count of the loaded sessions, first in the toolbar's controls. */
  count?: ReactNode
  /** The view menu, portalled into the top bar beside the breadcrumb. */
  viewMenu?: ReactNode
  /** The inline form that names a view, shown under the search row. */
  viewPanel?: ReactNode
  /** Clear, save, and reset buttons at the end of the filter row. */
  viewActions?: ReactNode
}

/**
 * Search, filter chips, sort, and column controls of the sessions list.
 *
 * Mirrors the cases header: applied filters show as chips, and the "Filter"
 * button adds another.
 */
export function SessionsHeader({
  selection,
  filters,
  onFiltersChange,
  orderBy,
  sort,
  onSortChange,
  columns,
  onToggleColumn,
  caseId,
  onClearCaseFilter,
  count,
  viewMenu,
  viewPanel,
  viewActions,
}: SessionsHeaderProps) {
  const workspaceId = useWorkspaceId()
  const { members } = useWorkspaceMembers(workspaceId)
  const { presets } = useAgentPresets(workspaceId)

  const userOptions = useMemo<FilterOption<string>[]>(
    () => [
      { value: "me", label: "Me", icon: UserIcon },
      ...(members ?? []).map((member) => ({
        value: member.user_id,
        label:
          [member.first_name, member.last_name].filter(Boolean).join(" ") ||
          member.email,
        renderIcon: () => (
          <UserAvatar
            email={member.email}
            firstName={member.first_name}
            className="size-4"
            fallbackClassName="text-[8px]"
          />
        ),
      })),
    ],
    [members]
  )
  const presetOptions = useMemo<FilterOption<string>[]>(
    () =>
      (presets ?? []).map((preset) => ({
        value: preset.id,
        label: preset.name,
        icon: MousePointerClickIcon,
      })),
    [presets]
  )

  // Type, created by, and preset take one value on the API, so their pickers
  // keep only the most recent choice.
  function single(next: string[], current: string | null): string | null {
    return next.find((value) => value !== current) ?? null
  }
  const typeValue = filters.entityType === "all" ? [] : [filters.entityType]
  const userValue = filters.createdBy ? [filters.createdBy] : []
  const presetValue = filters.agentPresetId ? [filters.agentPresetId] : []
  const setType = (next: string[]) =>
    onFiltersChange({
      entityType:
        (single(
          next,
          filters.entityType === "all" ? null : filters.entityType
        ) as AgentSessionEntity | null) ?? "all",
    })
  const setUser = (next: string[]) =>
    onFiltersChange({ createdBy: single(next, filters.createdBy) })
  const setPreset = (next: string[]) =>
    onFiltersChange({ agentPresetId: single(next, filters.agentPresetId) })
  const setStatuses = (next: string[]) =>
    onFiltersChange({ statuses: next as AgentSessionStatusGroup[] })

  const properties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "status",
      label: "Status",
      icon: <CircleDotIcon className={ICON_CLASS} />,
      options: STATUS_OPTIONS,
      value: filters.statuses,
      onChange: setStatuses,
    },
    {
      kind: "multi",
      key: "type",
      label: "Type",
      icon: <LayersIcon className={ICON_CLASS} />,
      options: TYPE_OPTIONS,
      value: typeValue,
      onChange: setType,
    },
    {
      kind: "multi",
      key: "created_by",
      label: "Created by",
      icon: <UserIcon className={ICON_CLASS} />,
      options: userOptions,
      value: userValue,
      onChange: setUser,
    },
    {
      kind: "multi",
      key: "agent_preset",
      label: "Agent preset",
      icon: <MousePointerClickIcon className={ICON_CLASS} />,
      options: presetOptions,
      value: presetValue,
      onChange: setPreset,
    },
    {
      kind: "date",
      key: "updated",
      label: "Updated",
      icon: <ClockIcon className={ICON_CLASS} />,
      value: filters.updatedAfter,
      onChange: (value) => onFiltersChange({ updatedAfter: value }),
    },
    {
      kind: "date",
      key: "created",
      label: "Created",
      icon: <CalendarIcon className={ICON_CLASS} />,
      value: filters.createdAfter,
      onChange: (value) => onFiltersChange({ createdAfter: value }),
    },
  ]

  const hasChips =
    filters.statuses.length > 0 ||
    typeValue.length > 0 ||
    userValue.length > 0 ||
    presetValue.length > 0 ||
    isDateFilterActive(filters.updatedAfter) ||
    isDateFilterActive(filters.createdAfter) ||
    caseId !== null
  const noMode = () => {}

  return (
    <>
      <PageToolbar
        actions={
          <>
            {count}
            <ListColumnPicker
              options={COLUMN_OPTIONS}
              visibleColumnIds={columns}
              onToggle={(id) => {
                const column = SESSION_COLUMN_IDS.find((item) => item === id)
                if (column) {
                  onToggleColumn(column)
                }
              }}
            />
          </>
        }
      >
        {viewMenu && <CaseViewHeaderPortal>{viewMenu}</CaseViewHeaderPortal>}
        <ListHeaderSearch
          aria-label="Search sessions"
          placeholder="Search sessions..."
          value={filters.searchQuery}
          onChange={(e) => onFiltersChange({ searchQuery: e.target.value })}
        />
      </PageToolbar>

      {viewPanel}

      <PageFilterBar
        selection={selection}
        className="flex-nowrap items-start"
        trailing={
          <>
            <ListSortSelect
              options={SORT_OPTIONS}
              field={orderBy}
              direction={sort}
              onChange={onSortChange}
            />
            {viewActions}
          </>
        }
      >
        <fieldset className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Session filters</legend>
          {caseId && (
            <div
              className="flex h-6 max-w-56 items-center gap-1.5 rounded-md border border-input px-2 text-xs"
              title={caseId}
            >
              <span className="shrink-0 text-muted-foreground">
                Filtered by case
              </span>
              <span className="truncate font-mono">{caseId.slice(0, 8)}</span>
              <button
                type="button"
                aria-label="Clear case filter"
                className="ml-0.5 rounded-sm text-muted-foreground hover:text-foreground focus:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
                onClick={onClearCaseFilter}
              >
                <XIcon className="size-3.5" />
              </button>
            </div>
          )}
          {filters.statuses.length > 0 && (
            <CaseMultiFilterChip
              label="Status"
              icon={<CircleDotIcon className={ICON_CLASS} />}
              noun="statuses"
              options={STATUS_OPTIONS}
              value={filters.statuses}
              onChange={setStatuses}
              mode="include"
              onModeChange={noMode}
              allowExclude={false}
            />
          )}
          {typeValue.length > 0 && (
            <CaseMultiFilterChip
              label="Type"
              icon={<LayersIcon className={ICON_CLASS} />}
              noun="types"
              options={TYPE_OPTIONS}
              value={typeValue}
              onChange={setType}
              mode="include"
              onModeChange={noMode}
              allowExclude={false}
            />
          )}
          {userValue.length > 0 && (
            <CaseMultiFilterChip
              label="Created by"
              icon={<UserIcon className={ICON_CLASS} />}
              noun="users"
              options={userOptions}
              value={userValue}
              onChange={setUser}
              mode="include"
              onModeChange={noMode}
              allowExclude={false}
            />
          )}
          {presetValue.length > 0 && (
            <CaseMultiFilterChip
              label="Agent preset"
              icon={<MousePointerClickIcon className={ICON_CLASS} />}
              noun="presets"
              options={presetOptions}
              value={presetValue}
              onChange={setPreset}
              mode="include"
              onModeChange={noMode}
              allowExclude={false}
            />
          )}
          {isDateFilterActive(filters.updatedAfter) && (
            <CaseDateFilterChip
              label="Updated"
              icon={<ClockIcon className={ICON_CLASS} />}
              value={filters.updatedAfter}
              onChange={(value) => onFiltersChange({ updatedAfter: value })}
              onRemove={() =>
                onFiltersChange({ updatedAfter: DEFAULT_DATE_FILTER })
              }
            />
          )}
          {isDateFilterActive(filters.createdAfter) && (
            <CaseDateFilterChip
              label="Created"
              icon={<CalendarIcon className={ICON_CLASS} />}
              value={filters.createdAfter}
              onChange={(value) => onFiltersChange({ createdAfter: value })}
              onRemove={() =>
                onFiltersChange({ createdAfter: DEFAULT_DATE_FILTER })
              }
            />
          )}
          <CaseAddFilterMenu properties={properties} showLabel={!hasChips} />
        </fieldset>
      </PageFilterBar>
    </>
  )
}
