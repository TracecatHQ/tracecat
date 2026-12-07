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
import { memo, useCallback, useMemo, useState } from "react"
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
  describePermissionLevel,
  getAvailableLevels,
  getCategoryPermissionLevel,
  getCategoryScopes,
  LEVEL_LABELS,
  type PermissionLevel,
} from "@/lib/rbac"

/** Icons for permission categories, matching the sidebar entries. */
export const CATEGORY_ICONS: Record<string, LucideIcon> = {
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

const SUMMARY_SCOPE_COUNT = 3

/** Props for one permission category row. */
export interface ScopeCategoryRowProps {
  categoryKey: string
  category: { label: string; description: string; resources: string[] }
  scopes: ScopeRead[]
  selectedScopeIds: Set<string>
  /** Show the scope grid regardless of the row's own toggle, e.g. while filtering. */
  forceExpanded?: boolean
  onScopeToggle: (scopeId: string, checked: boolean) => void
  onLevelChange: (categoryResources: string[], level: PermissionLevel) => void
}

/** A permission category: level menu, scope summary, and a scope grid on expand. */
export const ScopeCategoryRow = memo(function ScopeCategoryRow({
  categoryKey,
  category,
  scopes,
  selectedScopeIds,
  forceExpanded = false,
  onScopeToggle,
  onLevelChange,
}: ScopeCategoryRowProps) {
  const [isExpanded, setIsExpanded] = useState(false)
  const expanded = isExpanded || forceExpanded

  const categoryScopes = useMemo(
    () => getCategoryScopes(category.resources, scopes),
    [scopes, category.resources]
  )
  const currentLevel = useMemo(
    () =>
      getCategoryPermissionLevel(category.resources, scopes, selectedScopeIds),
    [category.resources, scopes, selectedScopeIds]
  )
  const levelOptions = useMemo(
    () =>
      getAvailableLevels(categoryKey, currentLevel).map((level) => ({
        level,
        description: describePermissionLevel(category.resources, scopes, level),
      })),
    [categoryKey, currentLevel, category.resources, scopes]
  )
  const summary = useMemo(() => {
    const selected = categoryScopes
      .filter((scope) => selectedScopeIds.has(scope.id))
      .map((scope) => scope.name)
    if (selected.length === 0) return ""
    const shown = selected.slice(0, SUMMARY_SCOPE_COUNT).join(", ")
    const more = selected.length > SUMMARY_SCOPE_COUNT ? " …" : ""
    return `${selected.length}/${categoryScopes.length} · ${shown}${more}`
  }, [categoryScopes, selectedScopeIds])

  const handleLevelChange = useCallback(
    (value: string) => {
      const level = value as PermissionLevel
      if (level === "mixed") return
      onLevelChange(category.resources, level)
    },
    [category.resources, onLevelChange]
  )

  if (categoryScopes.length === 0) return null

  const CategoryIcon = CATEGORY_ICONS[categoryKey] ?? BoxIcon
  const CurrentLevelIcon = LEVEL_ICONS[currentLevel]

  return (
    <div className="border-b border-border/50 last:border-b-0">
      <div className="grid h-10 grid-cols-[20px_150px_minmax(0,1fr)_132px] items-center gap-2 pl-3 pr-2">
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
        <span
          className="flex min-w-0 items-center gap-2 text-sm font-medium"
          title={category.description}
        >
          <CategoryIcon className="size-4 shrink-0 text-muted-foreground" />
          <span className="truncate">{category.label}</span>
        </span>
        <span className="truncate font-mono text-[11px] text-muted-foreground">
          {summary}
        </span>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              aria-label={`${category.label} access: ${LEVEL_LABELS[currentLevel]}`}
              className="h-7 w-full justify-start gap-1.5 px-2 text-xs"
            >
              <CurrentLevelIcon className="size-3.5 text-muted-foreground" />
              {LEVEL_LABELS[currentLevel]}
              <ChevronDownIcon className="ml-auto size-3.5 text-muted-foreground" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            align="end"
            className="min-w-[var(--radix-dropdown-menu-trigger-width)]"
          >
            <DropdownMenuRadioGroup
              value={currentLevel}
              onValueChange={handleLevelChange}
            >
              {levelOptions.map(({ level, description }) => {
                const LevelIcon = LEVEL_ICONS[level]
                return (
                  <DropdownMenuRadioItem
                    key={level}
                    value={level}
                    className="gap-2"
                    title={description}
                  >
                    <LevelIcon className="size-3.5 text-muted-foreground" />
                    {LEVEL_LABELS[level]}
                  </DropdownMenuRadioItem>
                )
              })}
            </DropdownMenuRadioGroup>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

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
                      <Checkbox
                        aria-label={scope.name}
                        title={scope.description ?? scope.name}
                        checked={selectedScopeIds.has(scope.id)}
                        onCheckedChange={(checked) =>
                          onToggle(scope.id, checked === true)
                        }
                        className="align-middle"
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
