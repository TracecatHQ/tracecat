"use client"

import { BoxIcon, SearchIcon } from "lucide-react"
import { type SetStateAction, useCallback, useMemo, useState } from "react"
import type { ScopeRead } from "@/client"
import { ActionScopePickerDialog } from "@/components/rbac/action-scope-picker-dialog"
import {
  AccessMenu,
  type AccessOption,
  LEVEL_ICONS,
  PERMISSION_ROW_GRID,
  ScopeCategoryRow,
} from "@/components/rbac/scope-category-row"
import { Button } from "@/components/ui/button"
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
  summarizeNames,
  withoutDeprecatedScopes,
} from "@/lib/rbac"
import { cn } from "@/lib/utils"

const ACTIONS_CATEGORY = RESOURCE_CATEGORIES.actions
// Actions get their own row; every other category is a level row.
const RESOURCE_CATEGORY_ENTRIES = Object.entries(RESOURCE_CATEGORIES).filter(
  ([, category]) => category !== ACTIONS_CATEGORY
)

const ACTION_MODE_OPTIONS: AccessOption<ActionAccessMode>[] = [
  {
    value: "none",
    label: "None",
    description: "Can't run registry actions",
    icon: LEVEL_ICONS.none,
  },
  {
    value: "all",
    label: "All actions",
    description: "Every action, including ones added later",
    icon: BoxIcon,
  },
  {
    value: "selected",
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
}

/** Per-resource access levels, a scope grid per resource, and registry actions. */
export function PermissionsEditor({
  scopes,
  selectedScopeIds,
  onSelectedScopeIdsChange,
}: PermissionsEditorProps) {
  const [filter, setFilter] = useState("")
  const [pickerOpen, setPickerOpen] = useState(false)
  const query = filter.trim().toLowerCase()

  const actionScopes = useMemo(
    () => getCategoryScopes(ACTIONS_CATEGORY.resources, scopes),
    [scopes]
  )
  const pickableActionScopes = useMemo(
    () => actionScopes.filter((scope) => scope.name !== ALL_ACTIONS_SCOPE_NAME),
    [actionScopes]
  )
  const actionMode = useMemo(
    () => getActionAccessMode(actionScopes, selectedScopeIds),
    [actionScopes, selectedScopeIds]
  )

  const scopeCount = useMemo(() => {
    let total = 0
    for (const category of Object.values(RESOURCE_CATEGORIES)) {
      total += getCategoryScopes(category.resources, scopes).filter((scope) =>
        selectedScopeIds.has(scope.id)
      ).length
    }
    return total
  }, [scopes, selectedScopeIds])

  const visibleCategories = useMemo(
    () =>
      RESOURCE_CATEGORY_ENTRIES.filter(
        ([, category]) =>
          !query ||
          category.label.toLowerCase().includes(query) ||
          getCategoryScopes(category.resources, scopes).some((scope) =>
            scope.name.toLowerCase().includes(query)
          )
      ),
    [scopes, query]
  )
  const actionsVisible = useMemo(
    () =>
      actionScopes.length > 0 &&
      (!query ||
        ACTIONS_CATEGORY.label.toLowerCase().includes(query) ||
        actionScopes.some(
          (scope) =>
            scope.name.toLowerCase().includes(query) ||
            getActionScopeKey(scope)?.toLowerCase().includes(query)
        )),
    [actionScopes, query]
  )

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

  function handleActionModeChange(mode: ActionAccessMode) {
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
    const groups = new Set<string>()
    for (const scope of selected) {
      const group = getActionScopeGroup(scope)
      if (group) groups.add(group)
    }
    return `${selected.length} actions · ${summarizeNames([...groups])}`
  }, [actionMode, actionScopes, pickableActionScopes, selectedScopeIds])

  const currentActionOption =
    ACTION_MODE_OPTIONS.find((option) => option.value === actionMode) ??
    ACTION_MODE_OPTIONS[0]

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
          <div className={cn(PERMISSION_ROW_GRID, "min-h-11")}>
            <span />
            <span className="flex items-center gap-2 text-sm font-medium">
              <BoxIcon className="size-4 shrink-0 text-muted-foreground" />
              {ACTIONS_CATEGORY.label}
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
            <AccessMenu
              ariaLabel={`Actions access: ${currentActionOption.label}`}
              current={currentActionOption}
              value={actionMode}
              options={ACTION_MODE_OPTIONS}
              onValueChange={handleActionModeChange}
            />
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
        onDone={replaceActionScopes}
      />
    </div>
  )
}
