"use client"

import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useCallback, useMemo, useState } from "react"
import type {
  CaseListLayout,
  CaseViewDetail,
  CaseViewVisibility,
} from "@/client"
import { normalizeVisibleColumnIds } from "@/hooks/use-case-column-visibility"
import { useCaseView, useCaseViewMutations } from "@/hooks/use-case-views"
import {
  clearPersistedCasesFilterState,
  type UseCasesResult,
} from "@/hooks/use-cases"
import { DEFAULT_CASES_FILTERS } from "@/lib/case-query"
import {
  type CaseViewFilters,
  columnsEqual,
  sortToView,
  viewQueriesEqual,
  viewSaveBlocker,
  viewToFilters,
} from "@/lib/case-views"

/** The URL search parameter that names the open case view. */
export const VIEW_PARAM = "view"

/** Explicit `?view=all` override so users can open All cases even with a default view set. */
export const ALL_CASE_VIEWS_PARAM = "all"

/** The view named in the URL (or workspace default), loaded and split for the filter bar. */
export interface ActiveCaseView {
  /** The resolved view ID, or null when no view is open. */
  viewId: string | null
  view: CaseViewDetail | null
  mapped: CaseViewFilters | null
  isLoading: boolean
  /** The view could not be loaded, for example because it was deleted. */
  isError: boolean
  /** True when `viewId` came from the workspace default rather than `?view=`. */
  isUsingDefault: boolean
  selectView: (viewId: string | null) => void
}

/**
 * Read `?view=` from the URL (falling back to the workspace default view)
 * and load that case view.
 *
 * The cases page mounts its list once per view (keyed by `viewId`) with the
 * view's filters as the starting state, so nothing here has to be applied
 * or undone later.
 *
 * @param enabled - Whether views are available (the case add-ons
 *   entitlement). When false, `?view=` and the default view are ignored.
 * @param defaultViewId - Workspace default case view ID, used when `?view=` is omitted.
 */
export function useActiveCaseView(
  workspaceId: string,
  enabled = true,
  defaultViewId: string | null = null
): ActiveCaseView {
  const searchParams = useSearchParams()
  const router = useRouter()
  const pathname = usePathname()
  const urlViewParam = searchParams?.get(VIEW_PARAM) ?? null
  const isUsingDefault =
    enabled && urlViewParam === null && defaultViewId !== null
  let viewId: string | null = null
  if (enabled) {
    if (urlViewParam === ALL_CASE_VIEWS_PARAM) {
      viewId = null
    } else if (urlViewParam !== null) {
      viewId = urlViewParam
    } else {
      viewId = defaultViewId
    }
  }
  const { data, isLoading, isError } = useCaseView(workspaceId, viewId)
  const view = viewId !== null && data?.id === viewId ? data : null
  const mapped = useMemo(() => (view ? viewToFilters(view) : null), [view])

  const selectView = useCallback(
    (nextViewId: string | null) => {
      const params = new URLSearchParams(searchParams?.toString())
      if (nextViewId === null) {
        if (defaultViewId !== null) {
          params.set(VIEW_PARAM, ALL_CASE_VIEWS_PARAM)
        } else {
          params.delete(VIEW_PARAM)
        }
      } else {
        params.set(VIEW_PARAM, nextViewId)
      }
      const query = params.toString()
      router.push(query ? `${pathname}?${query}` : (pathname ?? ""))
    },
    [defaultViewId, pathname, router, searchParams]
  )

  return {
    viewId,
    view,
    mapped,
    isLoading,
    isError,
    isUsingDefault,
    selectView,
  }
}

/** The columns the list shows, and how to change them. */
export interface ViewColumns {
  /** Columns chosen for the open view, or null to use the user's own. */
  columns: string[] | null
  /** The normalized columns to show and fetch. */
  visibleColumnIds: string[]
  toggleColumn: (columnId: string) => void
  /** Go back to the view's saved columns. */
  resetColumns: () => void
}

/**
 * Track the visible columns for the open view, or the user's own without one.
 *
 * A view keeps its own column choice; changing it marks the view as modified
 * rather than changing the user's browser setting.
 */
export function useViewColumns({
  view,
  personalColumns,
  togglePersonalColumn,
  knownColumnIds,
}: {
  view: CaseViewDetail | null
  personalColumns: string[]
  togglePersonalColumn: (columnId: string) => void
  knownColumnIds?: Set<string>
}): ViewColumns {
  const [columns, setColumns] = useState<string[] | null>(view?.columns ?? null)
  const visibleColumnIds =
    view && columns !== null
      ? normalizeVisibleColumnIds(columns, knownColumnIds)
      : personalColumns

  const toggleColumn = useCallback(
    (columnId: string) => {
      if (!view) {
        togglePersonalColumn(columnId)
        return
      }
      const base = normalizeVisibleColumnIds(
        columns ?? personalColumns,
        knownColumnIds
      )
      setColumns(
        base.includes(columnId)
          ? base.filter((id) => id !== columnId)
          : normalizeVisibleColumnIds([...base, columnId], knownColumnIds)
      )
    },
    [view, columns, personalColumns, knownColumnIds, togglePersonalColumn]
  )
  const resetColumns = useCallback(
    () => setColumns(view?.columns ?? null),
    [view]
  )

  return { columns, visibleColumnIds, toggleColumn, resetColumns }
}

/** The case list layout to show, and how to change it. */
export interface ViewLayout {
  /** Layout chosen for the open view, or null to use the user's own. */
  layout: CaseListLayout | null
  /** The layout to show. */
  effectiveLayout: CaseListLayout
  setLayout: (layout: CaseListLayout) => void
  /** Go back to the view's saved layout. */
  resetLayout: () => void
}

/**
 * Track the layout for the open view, or the user's own without one.
 *
 * Like columns, changing the layout of an open view marks it as modified
 * rather than changing the user's browser setting.
 */
export function useViewLayout({
  view,
  personalLayout,
  setPersonalLayout,
}: {
  view: CaseViewDetail | null
  personalLayout: CaseListLayout
  setPersonalLayout: (layout: CaseListLayout) => void
}): ViewLayout {
  const [layout, setViewLayout] = useState<CaseListLayout | null>(
    view?.layout ?? null
  )
  const effectiveLayout = view && layout !== null ? layout : personalLayout

  const setLayout = useCallback(
    (next: CaseListLayout) => {
      if (view) {
        setViewLayout(next)
      } else {
        setPersonalLayout(next)
      }
    },
    [view, setPersonalLayout]
  )
  const resetLayout = useCallback(
    () => setViewLayout(view?.layout ?? null),
    [view]
  )

  return { layout, effectiveLayout, setLayout, resetLayout }
}

/** What the cases page needs to show and change the open view. */
export interface CaseViewControls {
  active: ActiveCaseView
  /** The open view's filters, sort, columns, or layout differ from its saved ones. */
  isModified: boolean
  save: () => Promise<void>
  saveAsNew: (name: string, visibility: CaseViewVisibility) => Promise<void>
  reset: () => void
  /** Open the built-in "All cases" view and restore its default filters. */
  selectAllCases: () => void
  isSaving: boolean
  /** Why the current search cannot be saved, or null when it can. */
  saveBlockedReason: string | null
}

/** Track changes against the open view, and save, duplicate, or reset it. */
export function useCaseViewControls({
  workspaceId,
  active,
  cases,
  viewColumns,
  personalColumns,
  viewLayout,
  personalLayout,
}: {
  workspaceId: string
  active: ActiveCaseView
  cases: Pick<
    UseCasesResult,
    "filters" | "appliedSearchQuery" | "search" | "replaceFilters"
  >
  viewColumns: ViewColumns
  personalColumns: string[]
  viewLayout: ViewLayout
  personalLayout: CaseListLayout
}): CaseViewControls {
  const { createView, updateView } = useCaseViewMutations(workspaceId)
  const { view, mapped } = active
  const { replaceFilters } = cases
  const { columns, resetColumns } = viewColumns
  const { layout, resetLayout } = viewLayout

  // Save what the list searched: its query, and the sort for its applied
  // search, not text still being typed.
  const { query: currentQuery, noMatch } = cases.search
  const saveBlockedReason = viewSaveBlocker(noMatch, mapped?.emptyRules)
  const currentSort = useMemo(
    () =>
      sortToView({ ...cases.filters, searchQuery: cases.appliedSearchQuery }),
    [cases.filters, cases.appliedSearchQuery]
  )

  const isModified = useMemo(() => {
    if (!view || !mapped) {
      return false
    }
    return (
      !viewQueriesEqual(currentQuery, mapped.savedQuery) ||
      currentSort.order_by !== mapped.savedSort.order_by ||
      currentSort.sort !== mapped.savedSort.sort ||
      (columns !== null && !columnsEqual(columns, view.columns)) ||
      (layout !== null && layout !== (view.layout ?? null))
    )
  }, [view, mapped, currentQuery, currentSort, columns, layout])

  const save = useCallback(async () => {
    if (!view || !view.can_edit || saveBlockedReason) {
      return
    }
    const updated = await updateView.mutateAsync({
      viewId: view.id,
      requestBody: {
        query: currentQuery,
        order_by: currentSort.order_by,
        sort: currentSort.sort,
        columns: columns ?? view.columns ?? null,
        layout: layout ?? view.layout ?? null,
      },
    })
    const saved = viewToFilters({
      ...view,
      ...updated,
      empty_rules: {},
    }).filters
    replaceFilters({
      ...saved,
      searchQuery: cases.filters.searchQuery,
      searchMode: updated.query.search_term
        ? saved.searchMode
        : cases.filters.searchMode,
      includeSubCases: updated.query.search_term
        ? cases.filters.includeSubCases
        : saved.includeSubCases,
    })
  }, [
    view,
    updateView,
    replaceFilters,
    cases.filters.searchQuery,
    cases.filters.searchMode,
    cases.filters.includeSubCases,
    currentQuery,
    currentSort,
    columns,
    layout,
    saveBlockedReason,
  ])

  const saveAsNew = useCallback(
    async (name: string, visibility: CaseViewVisibility) => {
      if (saveBlockedReason) {
        return
      }
      const created = await createView.mutateAsync({
        name,
        visibility,
        query: currentQuery,
        order_by: currentSort.order_by,
        sort: currentSort.sort,
        columns: columns ?? (view ? view.columns : personalColumns) ?? null,
        layout: layout ?? (view ? view.layout : personalLayout) ?? null,
      })
      active.selectView(created.id)
    },
    [
      createView,
      currentQuery,
      currentSort,
      columns,
      layout,
      view,
      personalColumns,
      personalLayout,
      active,
      saveBlockedReason,
    ]
  )

  const reset = useCallback(() => {
    if (!mapped) {
      return
    }
    replaceFilters(mapped.filters)
    resetColumns()
    resetLayout()
  }, [mapped, replaceFilters, resetColumns, resetLayout])

  const selectAllCases = useCallback(() => {
    clearPersistedCasesFilterState(workspaceId)
    if (active.viewId === null) {
      replaceFilters(DEFAULT_CASES_FILTERS, { resetPagination: true })
      return
    }
    active.selectView(null)
  }, [workspaceId, active, replaceFilters])

  return {
    active,
    isModified,
    save,
    saveAsNew,
    reset,
    selectAllCases,
    isSaving: createView.isPending || updateView.isPending,
    saveBlockedReason,
  }
}
