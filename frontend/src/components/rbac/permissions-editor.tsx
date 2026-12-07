"use client"

import { BoxIcon, ChevronDownIcon, SearchIcon } from "lucide-react"
import { type SetStateAction, useCallback, useMemo, useState } from "react"
import type { ScopeRead } from "@/client"
import { ActionScopePickerDialog } from "@/components/rbac/action-scope-picker-dialog"
import {
  LEVEL_ICONS,
  ScopeCategoryRow,
} from "@/components/rbac/scope-category-row"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Input } from "@/components/ui/input"
import {
  type ActionAccessMode,
  ALL_ACTIONS_SCOPE_NAME,
  getActionAccessMode,
  getActionScopeGroup,
  getActionScopeKey,
  getAllActionsScopeIds,
  getCategoryScopes,
  getScopesForLevel,
  type PermissionLevel,
  RESOURCE_CATEGORIES,
  withoutDeprecatedScopes,
} from "@/lib/rbac"

const ACTIONS_CATEGORY_KEY = "actions"
const SUMMARY_GROUP_COUNT = 3

const ACTION_MODE_OPTIONS: {
  mode: ActionAccessMode
  label: string
  description: string
  icon: typeof BoxIcon
}[] = [
  {
    mode: "none",
    label: "None",
    description: "Can't run registry actions",
    icon: LEVEL_ICONS.none,
  },
  {
    mode: "all",
    label: "All actions",
    description: "Every action, including ones added later",
    icon: BoxIcon,
  },
  {
    mode: "selected",
    label: "Selected",
    description: "Only the actions you choose",
    icon: LEVEL_ICONS.mixed,
  },
]

/** Props for the shared role and service account permissions editor. */
export interface PermissionsEditorProps {
  scopes: ScopeRead[]
  selectedScopeIds: Set<string>
  onSelectedScopeIdsChange: (update: SetStateAction<Set<string>>) => void
  /** Filter resource categories to show (defaults to all). */
  categoryFilter?: (categoryKey: string) => boolean
}

/** Per-resource access levels, a scope grid per resource, and registry actions. */
export function PermissionsEditor({
  scopes,
  selectedScopeIds,
  onSelectedScopeIdsChange,
  categoryFilter,
}: PermissionsEditorProps) {
  const [filter, setFilter] = useState("")
  const [pickerOpen, setPickerOpen] = useState(false)
  const query = filter.trim().toLowerCase()

  const categories = useMemo(
    () =>
      Object.entries(RESOURCE_CATEGORIES).filter(
        ([key]) => !categoryFilter || categoryFilter(key)
      ),
    [categoryFilter]
  )
  const resourceCategories = useMemo(
    () => categories.filter(([key]) => key !== ACTIONS_CATEGORY_KEY),
    [categories]
  )
  const showActions = categories.some(([key]) => key === ACTIONS_CATEGORY_KEY)

  const actionScopes = useMemo(
    () =>
      showActions
        ? getCategoryScopes(RESOURCE_CATEGORIES.actions.resources, scopes)
        : [],
    [scopes, showActions]
  )
  const pickableActionScopes = useMemo(
    () => actionScopes.filter((scope) => scope.name !== ALL_ACTIONS_SCOPE_NAME),
    [actionScopes]
  )
  const actionMode = getActionAccessMode(actionScopes, selectedScopeIds)

  const scopeCount = useMemo(() => {
    let total = 0
    for (const [, category] of categories) {
      total += getCategoryScopes(category.resources, scopes).filter((scope) =>
        selectedScopeIds.has(scope.id)
      ).length
    }
    return total
  }, [categories, scopes, selectedScopeIds])

  const visibleCategories = useMemo(
    () =>
      resourceCategories.filter(
        ([, category]) =>
          !query ||
          category.label.toLowerCase().includes(query) ||
          getCategoryScopes(category.resources, scopes).some((scope) =>
            scope.name.toLowerCase().includes(query)
          )
      ),
    [resourceCategories, scopes, query]
  )
  const actionsVisible =
    actionScopes.length > 0 &&
    (!query ||
      "actions".includes(query) ||
      actionScopes.some(
        (scope) =>
          scope.name.toLowerCase().includes(query) ||
          getActionScopeKey(scope)?.toLowerCase().includes(query)
      ))

  const toggleScope = useCallback(
    (scopeId: string, checked: boolean) => {
      onSelectedScopeIdsChange((previous) => {
        const next = withoutDeprecatedScopes(previous, scopes)
        if (checked) next.add(scopeId)
        else next.delete(scopeId)
        return next
      })
    },
    [onSelectedScopeIdsChange, scopes]
  )

  const handleLevelChange = useCallback(
    (categoryResources: string[], level: PermissionLevel) => {
      onSelectedScopeIdsChange((previous) => {
        const next = withoutDeprecatedScopes(previous, scopes)
        for (const scope of getCategoryScopes(categoryResources, scopes)) {
          next.delete(scope.id)
        }
        for (const id of getScopesForLevel(categoryResources, scopes, level)) {
          next.add(id)
        }
        return next
      })
    },
    [onSelectedScopeIdsChange, scopes]
  )

  const replaceActionScopes = useCallback(
    (actionScopeIds: Iterable<string>) => {
      onSelectedScopeIdsChange((previous) => {
        const next = withoutDeprecatedScopes(previous, scopes)
        for (const scope of actionScopes) next.delete(scope.id)
        for (const id of actionScopeIds) next.add(id)
        return next
      })
    },
    [actionScopes, onSelectedScopeIdsChange, scopes]
  )

  function handleActionModeChange(value: string) {
    const mode = value as ActionAccessMode
    if (mode === "none") replaceActionScopes([])
    if (mode === "all") replaceActionScopes(getAllActionsScopeIds(actionScopes))
    if (mode === "selected") setPickerOpen(true)
  }

  const actionsSummary = useMemo(() => {
    if (actionMode === "none") return ""
    if (actionMode === "all") {
      return actionScopes.some((scope) => scope.name === ALL_ACTIONS_SCOPE_NAME)
        ? "Includes future actions"
        : "Every action"
    }
    const selected = pickableActionScopes.filter((scope) =>
      selectedScopeIds.has(scope.id)
    )
    const groups: string[] = []
    for (const scope of selected) {
      const group = getActionScopeGroup(scope)
      if (group && !groups.includes(group)) groups.push(group)
    }
    const shown = groups.slice(0, SUMMARY_GROUP_COUNT).join(", ")
    const more = groups.length > SUMMARY_GROUP_COUNT ? " …" : ""
    return `${selected.length} actions · ${shown}${more}`
  }, [actionMode, actionScopes, pickableActionScopes, selectedScopeIds])

  const currentActionOption =
    ACTION_MODE_OPTIONS.find((option) => option.mode === actionMode) ??
    ACTION_MODE_OPTIONS[0]
  const CurrentActionIcon = currentActionOption.icon

  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-center gap-2">
        <span className="text-sm font-medium">Permissions</span>
        <span className="text-xs text-muted-foreground">
          {scopeCount} scopes
        </span>
        <div className="relative ml-auto w-56">
          <SearchIcon className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
          <Input
            aria-label="Filter scopes"
            placeholder="Filter scopes, e.g. secret:read"
            value={filter}
            onChange={(event) => setFilter(event.target.value)}
            className="h-8 pl-8 text-xs"
          />
        </div>
      </div>
      <div className="rounded-md border">
        {visibleCategories.map(([key, category]) => (
          <ScopeCategoryRow
            key={key}
            categoryKey={key}
            category={category}
            scopes={scopes}
            selectedScopeIds={selectedScopeIds}
            forceExpanded={query.length > 0}
            onScopeToggle={toggleScope}
            onLevelChange={handleLevelChange}
          />
        ))}
        {actionsVisible && (
          <div className="grid min-h-11 grid-cols-[20px_150px_minmax(0,1fr)_132px] items-center gap-2 pl-3 pr-2">
            <span />
            <span className="flex items-center gap-2 text-sm font-medium">
              <BoxIcon className="size-4 shrink-0 text-muted-foreground" />
              Actions
            </span>
            <span className="flex min-w-0 items-center gap-2">
              <span className="truncate text-xs text-muted-foreground">
                {actionsSummary}
              </span>
              {actionMode === "selected" && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  className="h-7 shrink-0 px-2 text-xs"
                  onClick={() => setPickerOpen(true)}
                >
                  Choose actions
                </Button>
              )}
            </span>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  aria-label={`Actions access: ${currentActionOption.label}`}
                  className="h-7 w-full justify-start gap-1.5 px-2 text-xs"
                >
                  <CurrentActionIcon className="size-3.5 text-muted-foreground" />
                  {currentActionOption.label}
                  <ChevronDownIcon className="ml-auto size-3.5 text-muted-foreground" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent
                align="end"
                className="min-w-[var(--radix-dropdown-menu-trigger-width)]"
              >
                <DropdownMenuRadioGroup
                  value={actionMode}
                  onValueChange={handleActionModeChange}
                >
                  {ACTION_MODE_OPTIONS.map((option) => {
                    const OptionIcon = option.icon
                    return (
                      <DropdownMenuRadioItem
                        key={option.mode}
                        value={option.mode}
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
          </div>
        )}
        {visibleCategories.length === 0 && !actionsVisible && (
          <p className="p-4 text-sm text-muted-foreground">
            No permissions match.
          </p>
        )}
      </div>
      <ActionScopePickerDialog
        open={pickerOpen}
        onOpenChange={setPickerOpen}
        actionScopes={pickableActionScopes}
        selectedScopeIds={selectedScopeIds}
        onDone={(actionScopeIds) => {
          // Done with nothing picked keeps All rather than revoking every action.
          if (actionScopeIds.size === 0 && actionMode === "all") return
          replaceActionScopes(actionScopeIds)
        }}
      />
    </div>
  )
}
