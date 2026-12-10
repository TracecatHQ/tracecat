"use client"

import {
  BanIcon,
  BlocksIcon,
  BoxIcon,
  Building2Icon,
  ChevronDownIcon,
  ChevronRightIcon,
  ClipboardListIcon,
  EyeIcon,
  GitBranchIcon,
  KeyRoundIcon,
  LayersIcon,
  type LucideIcon,
  MousePointerClickIcon,
  PencilIcon,
  PlayIcon,
  Settings2Icon,
  ShieldIcon,
  SlidersHorizontalIcon,
  Table2Icon,
  WorkflowIcon,
} from "lucide-react"
import { memo, type ReactNode, useCallback, useMemo, useState } from "react"
import type { ScopeRead } from "@/client"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  ASSIGNABLE_LEVELS,
  type AssignableLevel,
  describePermissionLevel,
  getAvailableLevels,
  getCategoryPermissionLevel,
  LEVEL_LABELS,
  type PermissionLevel,
  type ResourceCategory,
  type ResourceCategoryKey,
  summarizeNames,
} from "@/lib/rbac"

/** Icons for permission categories, matching the sidebar entries. */
const CATEGORY_ICONS: Record<ResourceCategoryKey, LucideIcon> = {
  workflows: WorkflowIcon,
  forms: ClipboardListIcon,
  cases: LayersIcon,
  data: Table2Icon,
  agents: MousePointerClickIcon,
  secrets: KeyRoundIcon,
  integrations: BlocksIcon,
  gitSync: GitBranchIcon,
  workspace: Settings2Icon,
  organization: Building2Icon,
  actions: BoxIcon,
}

/** Icons for permission levels. */
export const LEVEL_ICONS: Record<PermissionLevel, LucideIcon> = {
  none: BanIcon,
  read: EyeIcon,
  write: PencilIcon,
  execute: PlayIcon,
  admin: ShieldIcon,
  mixed: SlidersHorizontalIcon,
}

/** One permissions row: optional chevron, icon and name, summary, access menu. */
export function PermissionRow({
  leading,
  icon: Icon,
  label,
  description,
  summary,
  menu,
}: {
  leading?: ReactNode
  icon: LucideIcon
  label: string
  description: string
  summary: ReactNode
  menu: ReactNode
}) {
  return (
    <div className="grid min-h-10 grid-cols-[20px_150px_minmax(0,1fr)_132px] items-center gap-2 pl-3 pr-2">
      {leading ?? <span />}
      <span
        className="flex min-w-0 items-center gap-2 text-sm font-medium"
        title={description}
      >
        <Icon className="size-4 shrink-0 text-muted-foreground" />
        <span className="truncate">{label}</span>
      </span>
      {summary}
      {menu}
    </div>
  )
}

/** One choice in an access menu; the description shows on hover. */
export interface AccessOption<T extends string> {
  value: T
  label: string
  description: string
  icon: LucideIcon
}

/** Ghost trigger plus a radio menu of icon and label choices. */
export function AccessMenu<T extends string>({
  ariaLabel,
  current,
  value,
  options,
  onValueChange,
}: {
  ariaLabel: string
  /** What the trigger shows; may be a value the menu does not offer, e.g. Custom. */
  current: { label: string; icon: LucideIcon }
  value: string
  options: AccessOption<T>[]
  onValueChange: (value: T) => void
}) {
  const CurrentIcon = current.icon
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="sm"
          aria-label={ariaLabel}
          className="h-7 w-full justify-start gap-1.5 px-2 text-xs"
        >
          <CurrentIcon className="size-3.5 text-muted-foreground" />
          {current.label}
          <ChevronDownIcon className="ml-auto size-3.5 text-muted-foreground" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="end"
        className="min-w-[var(--radix-dropdown-menu-trigger-width)]"
      >
        <DropdownMenuRadioGroup
          value={value}
          onValueChange={(next) => {
            const matched = options.find((option) => option.value === next)
            if (matched) onValueChange(matched.value)
          }}
        >
          {options.map((option) => {
            const OptionIcon = option.icon
            return (
              <DropdownMenuRadioItem
                key={option.value}
                value={option.value}
                className="gap-2"
                title={option.description}
              >
                <OptionIcon className="size-3.5 text-muted-foreground" />
                {option.label}
              </DropdownMenuRadioItem>
            )
          })}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

/** Props for one permission category row. */
interface ScopeCategoryRowProps {
  categoryKey: ResourceCategoryKey
  category: ResourceCategory
  /** The category's own scopes, from `getCategoryScopes`. */
  categoryScopes: ScopeRead[]
  selectedScopeIds: Set<string>
  /** Show the scope grid regardless of the row's own toggle, e.g. while filtering. */
  forceExpanded?: boolean
  onScopeToggle: (scopeId: string, checked: boolean) => void
  onLevelChange: (
    categoryKey: ResourceCategoryKey,
    level: AssignableLevel
  ) => void
}

/** A permission category: level menu, scope summary, and a scope grid on expand. */
export const ScopeCategoryRow = memo(function ScopeCategoryRow({
  categoryKey,
  category,
  categoryScopes,
  selectedScopeIds,
  forceExpanded = false,
  onScopeToggle,
  onLevelChange,
}: ScopeCategoryRowProps) {
  const [isExpanded, setIsExpanded] = useState(false)
  const expanded = isExpanded || forceExpanded

  const currentLevel = useMemo(
    () =>
      getCategoryPermissionLevel(
        category.resources,
        categoryScopes,
        selectedScopeIds
      ),
    [category.resources, categoryScopes, selectedScopeIds]
  )
  const allLevelOptions = useMemo(
    () =>
      ASSIGNABLE_LEVELS.map(
        (level): AccessOption<AssignableLevel> => ({
          value: level,
          label: LEVEL_LABELS[level],
          description: describePermissionLevel(
            category.resources,
            categoryScopes,
            level
          ),
          icon: LEVEL_ICONS[level],
        })
      ),
    [category.resources, categoryScopes]
  )
  const levelOptions = useMemo(() => {
    const available = getAvailableLevels(
      categoryKey,
      categoryScopes,
      currentLevel
    )
    return allLevelOptions.filter((option) => available.includes(option.value))
  }, [allLevelOptions, categoryKey, categoryScopes, currentLevel])
  const summary = useMemo(() => {
    const selected = categoryScopes
      .filter((scope) => selectedScopeIds.has(scope.id))
      .map((scope) => scope.name)
    if (selected.length === 0) return ""
    return `${selected.length}/${categoryScopes.length} · ${summarizeNames(selected)}`
  }, [categoryScopes, selectedScopeIds])

  const handleLevelChange = useCallback(
    (level: AssignableLevel) => onLevelChange(categoryKey, level),
    [categoryKey, onLevelChange]
  )

  if (categoryScopes.length === 0) return null

  return (
    <div className="border-b border-border/50 last:border-b-0">
      <PermissionRow
        leading={
          <button
            type="button"
            aria-expanded={expanded}
            aria-label={`Show ${category.label} scopes`}
            onClick={() => setIsExpanded(!isExpanded)}
            className="flex items-center text-muted-foreground hover:text-foreground"
          >
            {expanded ? (
              <ChevronDownIcon className="size-4" />
            ) : (
              <ChevronRightIcon className="size-4" />
            )}
          </button>
        }
        icon={CATEGORY_ICONS[categoryKey]}
        label={category.label}
        description={category.description}
        summary={
          <span className="truncate font-mono text-[11px] text-muted-foreground">
            {summary}
          </span>
        }
        menu={
          <AccessMenu
            ariaLabel={`${category.label} access: ${LEVEL_LABELS[currentLevel]}`}
            current={{
              label: LEVEL_LABELS[currentLevel],
              icon: LEVEL_ICONS[currentLevel],
            }}
            value={currentLevel}
            options={levelOptions}
            onValueChange={handleLevelChange}
          />
        }
      />

      {expanded && (
        <ScopeGrid
          scopes={categoryScopes}
          selectedScopeIds={selectedScopeIds}
          onToggle={onScopeToggle}
        />
      )}
    </div>
  )
})

/** Resources as rows and actions as columns, one checkbox per seeded scope. */
const ScopeGrid = memo(function ScopeGrid({
  scopes,
  selectedScopeIds,
  onToggle,
}: {
  scopes: ScopeRead[]
  selectedScopeIds: Set<string>
  onToggle: (scopeId: string, checked: boolean) => void
}) {
  const { actions, rows } = useMemo(() => {
    const actionOrder: string[] = []
    const byResource = new Map<string, Map<string, ScopeRead>>()
    for (const scope of scopes) {
      if (!actionOrder.includes(scope.action)) actionOrder.push(scope.action)
      const cells = byResource.get(scope.resource) ?? new Map()
      cells.set(scope.action, scope)
      byResource.set(scope.resource, cells)
    }
    const sortedRows = [...byResource.entries()].sort(([a], [b]) =>
      a.localeCompare(b)
    )
    return { actions: actionOrder, rows: sortedRows }
  }, [scopes])

  return (
    <div className="overflow-x-auto pb-3 pl-[62px] pr-3">
      <table className="border-collapse text-xs">
        <thead>
          <tr>
            <th className="w-44 py-1 pr-6 text-left font-medium text-muted-foreground">
              Resource
            </th>
            {actions.map((action) => (
              <th
                key={action}
                className="min-w-14 px-2 py-1 font-medium text-muted-foreground"
              >
                {action}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map(([resource, cells]) => (
            <tr key={resource} className="border-t border-border/50">
              <td className="py-1.5 pr-6 font-mono text-[11px]">{resource}</td>
              {actions.map((action) => {
                const scope = cells.get(action)
                return (
                  <td key={action} className="px-2 py-1.5 text-center">
                    {scope ? (
                      <ScopeCheckbox
                        scope={scope}
                        checked={selectedScopeIds.has(scope.id)}
                        onToggle={onToggle}
                      />
                    ) : (
                      <span
                        aria-hidden="true"
                        className="text-muted-foreground/40"
                      >
                        ·
                      </span>
                    )}
                  </td>
                )
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
})

/** One grid cell; memoized so a toggle re-renders only the cell that changed. */
const ScopeCheckbox = memo(function ScopeCheckbox({
  scope,
  checked,
  onToggle,
}: {
  scope: ScopeRead
  checked: boolean
  onToggle: (scopeId: string, checked: boolean) => void
}) {
  return (
    <Checkbox
      aria-label={scope.name}
      title={scope.description ?? scope.name}
      checked={checked}
      onCheckedChange={(value) => onToggle(scope.id, value === true)}
      className="align-middle"
    />
  )
})
