"use client"

import {
  CalendarIcon,
  Clock3,
  MousePointerClickIcon,
  TypeIcon,
} from "lucide-react"
import {
  FilterResetButton,
  ListCount,
  ListLimitSelect,
  ListPagination,
  ListViewSelect,
} from "@/components/dashboard/list-controls"
import { FilterMultiSelect } from "@/components/filters/filter-multi-select"
import { ListHeaderSearch } from "@/components/list-header-search"
import {
  type ListSortFieldOption,
  ListSortSelect,
  type ListSortValue,
} from "@/components/list-sort-select"
import { PageFilterBar, PageToolbar } from "@/components/page-toolbar"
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
        trailing={
          <ListLimitSelect
            value={limit}
            onChange={onLimitChange}
            disabled={isPaginationLoading}
          />
        }
      >
        {viewSwitchEnabled ? (
          <ListViewSelect value={view} onChange={onViewChange} />
        ) : null}
        <FilterMultiSelect
          placeholder="Agents"
          icon={MousePointerClickIcon}
          value={agentFilter.agentIds}
          options={agentFilter.options}
          onChange={agentFilter.setAgentIds}
          mode="include"
          onModeChange={() => {}}
          allowExclude={false}
          emptyMessage={agentFilter.emptyMessage}
        />
        <ListSortSelect
          value={sortBy}
          onChange={onSortByChange}
          options={SORT_FIELD_OPTIONS}
        />
        {hasFilters ? <FilterResetButton onReset={handleReset} /> : null}
      </PageFilterBar>
    </div>
  )
}
