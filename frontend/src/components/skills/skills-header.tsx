"use client"

import {
  CalendarIcon,
  Clock3,
  MousePointerClickIcon,
  TypeIcon,
} from "lucide-react"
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
import { ListHeaderSearch } from "@/components/list-header-search"
import {
  type ListSortFieldOption,
  ListSortSelect,
  type ListSortValue,
} from "@/components/list-sort-select"
import {
  PageFilterBar,
  type PageFilterBarProps,
  PageToolbar,
} from "@/components/page-toolbar"
import type { SkillAgentFilter } from "@/components/skills/use-skill-agent-filter"

export type SkillsSortField = "updated_at" | "created_at" | "name"
export type SkillsSortValue = ListSortValue<SkillsSortField>

export type SkillsViewMode = "folders" | "list"

export const DEFAULT_SKILL_SORT: SkillsSortValue = {
  field: "updated_at",
  direction: "desc",
}

const SORT_FIELD_OPTIONS: Array<ListSortFieldOption<SkillsSortField>> = [
  { value: "updated_at", label: "Updated", icon: Clock3 },
  { value: "created_at", label: "Created", icon: CalendarIcon },
  { value: "name", label: "Name", icon: TypeIcon },
]

function isDefaultSort(value: SkillsSortValue): boolean {
  return (
    value.field === DEFAULT_SKILL_SORT.field &&
    value.direction === DEFAULT_SKILL_SORT.direction
  )
}

interface SkillsHeaderProps {
  selection?: PageFilterBarProps["selection"]
  searchQuery: string
  onSearchChange: (query: string) => void
  sortBy: SkillsSortValue
  onSortByChange: (value: SkillsSortValue) => void
  agentFilter: SkillAgentFilter
  view: SkillsViewMode
  onViewChange: (view: SkillsViewMode) => void
  viewSwitchEnabled?: boolean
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
 * Toolbar and filter bands for the skills dashboard, in the workflows style:
 * search, count and pagination, then view, agent filter, sort and
 * limit.
 */
export function SkillsHeader({
  selection,
  searchQuery,
  onSearchChange,
  sortBy,
  onSortByChange,
  agentFilter,
  view,
  onViewChange,
  viewSwitchEnabled = true,
  totalCount,
  countLabel,
  limit,
  onLimitChange,
  hasPreviousPage,
  hasNextPage,
  onPreviousPage,
  onNextPage,
  isPaginationLoading = false,
}: SkillsHeaderProps) {
  const hasFilters =
    searchQuery.trim().length > 0 ||
    !isDefaultSort(sortBy) ||
    agentFilter.active

  const handleReset = () => {
    onSearchChange("")
    onSortByChange(DEFAULT_SKILL_SORT)
    if (agentFilter.active) agentFilter.setAgentIds([])
  }

  const skillFilterProperties: CaseFilterProperty[] = [
    {
      kind: "multi",
      key: "agent",
      label: "Agents",
      icon: (
        <MousePointerClickIcon className="size-3.5 text-muted-foreground" />
      ),
      options: agentFilter.options,
      value: agentFilter.agentIds,
      onChange: agentFilter.setAgentIds,
    },
  ]

  return (
    <div className="shrink-0">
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
          placeholder="Search skills..."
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
          <legend className="sr-only">Skill filters</legend>
          {viewSwitchEnabled ? (
            <ListViewSelect value={view} onChange={onViewChange} />
          ) : null}
          {agentFilter.active ? (
            <CaseMultiFilterChip
              label="Agents"
              noun="agent"
              icon={
                <MousePointerClickIcon className="size-3.5 text-muted-foreground" />
              }
              options={agentFilter.options}
              value={agentFilter.agentIds}
              onChange={agentFilter.setAgentIds}
              mode={agentFilter.mode}
              onModeChange={agentFilter.setMode}
            />
          ) : null}
          <CaseAddFilterMenu
            properties={skillFilterProperties}
            showLabel={!agentFilter.active}
          />
        </fieldset>
      </PageFilterBar>
    </div>
  )
}
