"use client"

import { usePathname, useRouter, useSearchParams } from "next/navigation"
import { useCallback, useMemo } from "react"
import {
  type AgentSessionViewRead,
  agentSessionViewsCreateAgentSessionView,
  agentSessionViewsDeleteAgentSessionView,
  agentSessionViewsListAgentSessionViews,
  agentSessionViewsListBuiltinAgentSessionViews,
  agentSessionViewsPinAgentSessionView,
  agentSessionViewsPinBuiltinAgentSessionView,
  agentSessionViewsUnpinAgentSessionView,
  agentSessionViewsUnpinBuiltinAgentSessionView,
  agentSessionViewsUpdateAgentSessionView,
  type ViewVisibility,
  type WorkflowRunViewRead,
  workflowRunViewsCreateWorkflowRunView,
  workflowRunViewsDeleteWorkflowRunView,
  workflowRunViewsListWorkflowRunViews,
  workflowRunViewsPinWorkflowRunView,
  workflowRunViewsUnpinWorkflowRunView,
  workflowRunViewsUpdateWorkflowRunView,
} from "@/client"
import { useEntitlements } from "@/hooks/use-entitlements"
import { retryHandler, type TracecatApiError } from "@/lib/errors"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

/** The URL search parameter that names the open run or session view. */
export const SAVED_VIEW_PARAM = "view"

/** Explicit `?view=all` override so users can open All runs/sessions even with a default view set. */
export const ALL_SAVED_VIEWS_PARAM = "all"

const VIEWS_PAGE_SIZE = 200
// A safety stop for the page loop; 50 pages is 10,000 saved views.
const VIEWS_MAX_PAGES = 50

/** Which list a set of saved views belongs to. */
export type SavedViewResource = "sessions" | "runs"

/** A run or session view, built-in or saved. */
export type SavedViewRead = AgentSessionViewRead | WorkflowRunViewRead

/** The fields saved with a view, besides its name and visibility. */
export interface SavedViewPayload<QueryT> {
  query: QueryT
  order_by: string | null
  sort: "asc" | "desc" | null
  columns: string[] | null
}

interface ViewPage<V> {
  items: V[]
  has_more?: boolean
  next_cursor?: string | null
}

/** The API calls behind one resource's views. */
interface SavedViewApi<V> {
  key: string
  listBuiltins: ((workspaceId: string) => Promise<V[]>) | null
  list: (
    workspaceId: string,
    limit: number,
    cursor?: string
  ) => Promise<ViewPage<V>>
  create: (workspaceId: string, body: unknown) => Promise<V>
  update: (workspaceId: string, viewId: string, body: unknown) => Promise<V>
  remove: (workspaceId: string, viewId: string) => Promise<unknown>
  pin: (workspaceId: string, view: V) => Promise<unknown>
  unpin: (workspaceId: string, view: V) => Promise<unknown>
}

const SESSION_VIEW_API: SavedViewApi<AgentSessionViewRead> = {
  key: "agent-session-views",
  listBuiltins: (workspaceId) =>
    agentSessionViewsListBuiltinAgentSessionViews({ workspaceId }),
  list: (workspaceId, limit, cursor) =>
    agentSessionViewsListAgentSessionViews({ workspaceId, limit, cursor }),
  create: (workspaceId, body) =>
    agentSessionViewsCreateAgentSessionView({
      workspaceId,
      requestBody: body as Parameters<
        typeof agentSessionViewsCreateAgentSessionView
      >[0]["requestBody"],
    }),
  update: (workspaceId, viewId, body) =>
    agentSessionViewsUpdateAgentSessionView({
      workspaceId,
      viewId,
      requestBody: body as Parameters<
        typeof agentSessionViewsUpdateAgentSessionView
      >[0]["requestBody"],
    }),
  remove: (workspaceId, viewId) =>
    agentSessionViewsDeleteAgentSessionView({ workspaceId, viewId }),
  pin: (workspaceId, view) =>
    view.kind === "builtin"
      ? agentSessionViewsPinBuiltinAgentSessionView({
          workspaceId,
          viewId: view.id,
          requestBody: {},
        })
      : agentSessionViewsPinAgentSessionView({
          workspaceId,
          viewId: view.id,
          requestBody: {},
        }),
  unpin: (workspaceId, view) =>
    view.kind === "builtin"
      ? agentSessionViewsUnpinBuiltinAgentSessionView({
          workspaceId,
          viewId: view.id,
        })
      : agentSessionViewsUnpinAgentSessionView({
          workspaceId,
          viewId: view.id,
        }),
}

const RUN_VIEW_API: SavedViewApi<WorkflowRunViewRead> = {
  key: "workflow-run-views",
  listBuiltins: null,
  list: (workspaceId, limit, cursor) =>
    workflowRunViewsListWorkflowRunViews({ workspaceId, limit, cursor }),
  create: (workspaceId, body) =>
    workflowRunViewsCreateWorkflowRunView({
      workspaceId,
      requestBody: body as Parameters<
        typeof workflowRunViewsCreateWorkflowRunView
      >[0]["requestBody"],
    }),
  update: (workspaceId, viewId, body) =>
    workflowRunViewsUpdateWorkflowRunView({
      workspaceId,
      viewId,
      requestBody: body as Parameters<
        typeof workflowRunViewsUpdateWorkflowRunView
      >[0]["requestBody"],
    }),
  remove: (workspaceId, viewId) =>
    workflowRunViewsDeleteWorkflowRunView({ workspaceId, viewId }),
  pin: (workspaceId, view) =>
    workflowRunViewsPinWorkflowRunView({
      workspaceId,
      viewId: view.id,
      requestBody: {},
    }),
  unpin: (workspaceId, view) =>
    workflowRunViewsUnpinWorkflowRunView({ workspaceId, viewId: view.id }),
}

function viewApi(resource: SavedViewResource): SavedViewApi<SavedViewRead> {
  return (
    resource === "sessions" ? SESSION_VIEW_API : RUN_VIEW_API
  ) as SavedViewApi<SavedViewRead>
}

/** The views a user can open, grouped the way the view menu lists them. */
export interface SavedViewLists<V extends SavedViewRead = SavedViewRead> {
  builtins: V[]
  /** The requesting user's personal views. */
  personal: V[]
  /** Views shared with the workspace. */
  shared: V[]
  /** The user's pinned views, built-in and saved, in pin order. */
  pinned: V[]
  /** Whether saved views are available (the custom views entitlement). */
  savedViewsEnabled: boolean
  isLoading: boolean
}

/**
 * Load the built-in and saved views of the runs or sessions list.
 *
 * Built-in views load on every tier. Saved views are only requested with the
 * custom views entitlement, so an unentitled workspace sends no failing call.
 *
 * @param enabled - Gate the requests, for example on the list's read scope.
 */
export function useSavedViews<V extends SavedViewRead = SavedViewRead>(
  resource: SavedViewResource,
  workspaceId: string,
  enabled = true
): SavedViewLists<V> {
  const api = viewApi(resource)
  const { hasEntitlement } = useEntitlements()
  const savedViewsEnabled = hasEntitlement("custom_views")
  const active = enabled && Boolean(workspaceId)

  const { data: builtins, isLoading: builtinsLoading } = useQuery<
    SavedViewRead[],
    TracecatApiError
  >({
    queryKey: [api.key, workspaceId, "builtins"],
    queryFn: () => api.listBuiltins?.(workspaceId) ?? Promise.resolve([]),
    enabled: active && api.listBuiltins !== null,
    retry: retryHandler,
  })
  const { data: saved, isLoading: savedLoading } = useQuery<
    SavedViewRead[],
    TracecatApiError
  >({
    queryKey: [api.key, workspaceId, "saved"],
    queryFn: async () => {
      // The menu and sidebar need every view the user can see, so follow the
      // cursor through all pages.
      const items: SavedViewRead[] = []
      let cursor: string | undefined
      for (let page = 0; page < VIEWS_MAX_PAGES; page++) {
        const response = await api.list(workspaceId, VIEWS_PAGE_SIZE, cursor)
        items.push(...response.items)
        if (!response.has_more || !response.next_cursor) {
          break
        }
        cursor = response.next_cursor
      }
      return items
    },
    enabled: active && savedViewsEnabled,
    retry: retryHandler,
  })

  return useMemo(() => {
    // Hide anything cached once the user loses access.
    const items = active && savedViewsEnabled ? (saved ?? []) : []
    const builtinItems = active ? (builtins ?? []) : []
    return {
      builtins: builtinItems as V[],
      personal: items.filter((view) => view.visibility === "personal") as V[],
      shared: items.filter((view) => view.visibility === "workspace") as V[],
      // Built-in and saved pins share one order.
      pinned: [...builtinItems, ...items]
        .filter((view) => view.pinned)
        .sort((a, b) => (a.pin_position ?? 0) - (b.pin_position ?? 0)) as V[],
      savedViewsEnabled,
      isLoading: builtinsLoading || savedLoading,
    }
  }, [
    builtins,
    saved,
    active,
    savedViewsEnabled,
    builtinsLoading,
    savedLoading,
  ])
}

/** Create, change, delete, pin, and unpin run or session views. */
export function useSavedViewMutations<QueryT>(
  resource: SavedViewResource,
  workspaceId: string
) {
  const api = viewApi(resource)
  const queryClient = useQueryClient()
  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: [api.key, workspaceId] })
  const invalidateWithWorkspace = () => {
    invalidate()
    queryClient.invalidateQueries({ queryKey: ["workspace", workspaceId] })
  }

  const createView = useMutation({
    mutationFn: (
      body: SavedViewPayload<QueryT> & {
        name: string
        visibility: ViewVisibility
      }
    ) => api.create(workspaceId, body),
    onSuccess: invalidate,
  })
  const updateView = useMutation({
    mutationFn: ({
      viewId,
      requestBody,
    }: {
      viewId: string
      requestBody: Partial<SavedViewPayload<QueryT>> & {
        name?: string
        visibility?: ViewVisibility
      }
    }) => api.update(workspaceId, viewId, requestBody),
    onSuccess: invalidateWithWorkspace,
  })
  const deleteView = useMutation({
    mutationFn: (viewId: string) => api.remove(workspaceId, viewId),
    onSuccess: invalidateWithWorkspace,
  })
  const pinView = useMutation({
    mutationFn: (view: SavedViewRead) => api.pin(workspaceId, view),
    onSuccess: invalidate,
  })
  const unpinView = useMutation({
    mutationFn: (view: SavedViewRead) => api.unpin(workspaceId, view),
    onSuccess: invalidate,
  })

  return { createView, updateView, deleteView, pinView, unpinView }
}

/** The view named by `?view=` (or workspace default), and how to switch views. */
export interface ActiveSavedView<V extends SavedViewRead = SavedViewRead> {
  /** The resolved view ID, or null when no view is open. */
  viewId: string | null
  /** The open view, or null while loading, when missing, or with none open. */
  view: V | null
  isLoading: boolean
  /** The URL explicitly names a view the user cannot open, for example a deleted one. */
  isMissing: boolean
  /** True when `viewId` came from the workspace default rather than `?view=`. */
  isUsingDefault: boolean
  selectView: (viewId: string | null) => void
}

/** Optional workspace default view resolution settings for `useActiveSavedView`. */
export interface ActiveSavedViewOptions {
  defaultViewId?: string | null
  isDefaultLoading?: boolean
}

/**
 * Resolve `?view=` (falling back to the workspace default view) against the
 * views the user can open.
 *
 * The page mounts its list once per view (keyed by `viewId`) with the view's
 * filters as the starting state, so nothing has to be applied or undone later.
 */
export function useActiveSavedView<V extends SavedViewRead>(
  lists: SavedViewLists<V>,
  options?: ActiveSavedViewOptions
): ActiveSavedView<V> {
  const searchParams = useSearchParams()
  const router = useRouter()
  const pathname = usePathname()
  const defaultViewId = options?.defaultViewId ?? null
  const isDefaultLoading = options?.isDefaultLoading ?? false
  const urlViewParam = searchParams?.get(SAVED_VIEW_PARAM) ?? null
  const isUsingDefault = urlViewParam === null && defaultViewId !== null

  let viewId: string | null = null
  if (urlViewParam === ALL_SAVED_VIEWS_PARAM) {
    viewId = null
  } else if (urlViewParam !== null) {
    viewId = urlViewParam
  } else {
    viewId = defaultViewId
  }

  const view = useMemo(() => {
    if (viewId === null) return null
    const all = [...lists.builtins, ...lists.personal, ...lists.shared]
    return all.find((item) => item.id === viewId) ?? null
  }, [viewId, lists.builtins, lists.personal, lists.shared])

  const selectView = useCallback(
    (nextViewId: string | null) => {
      const params = new URLSearchParams(searchParams?.toString())
      if (nextViewId === null) {
        if (defaultViewId !== null) {
          params.set(SAVED_VIEW_PARAM, ALL_SAVED_VIEWS_PARAM)
        } else {
          params.delete(SAVED_VIEW_PARAM)
        }
      } else {
        params.set(SAVED_VIEW_PARAM, nextViewId)
      }
      const query = params.toString()
      router.push(query ? `${pathname}?${query}` : (pathname ?? ""))
    },
    [defaultViewId, pathname, router, searchParams]
  )

  const waitingForDefault = urlViewParam === null && isDefaultLoading
  const waitingForView = viewId !== null && view === null && lists.isLoading
  const isLoading = waitingForDefault || waitingForView
  // Fail open if a configured workspace default is missing or unentitled.
  const isMissing =
    !isUsingDefault && viewId !== null && view === null && !lists.isLoading

  return {
    viewId: isUsingDefault && !isLoading && view === null ? null : viewId,
    view,
    isLoading,
    isMissing,
    isUsingDefault,
    selectView,
  }
}

/** The open view, whether the list has drifted from it, and how to save. */
export interface SavedViewControls<V extends SavedViewRead = SavedViewRead> {
  active: ActiveSavedView<V>
  lists: SavedViewLists<V>
  /** The list's filters, sort, or columns differ from the open view's. */
  isModified: boolean
  save: () => Promise<void>
  saveAsNew: (name: string, visibility: ViewVisibility) => Promise<void>
  /** Go back to the open view's saved filters, sort, and columns. */
  reset: () => void
  isSaving: boolean
}

function payloadKey(payload: SavedViewPayload<unknown>): string {
  // Drop empty values and order keys so equal searches compare equal.
  return JSON.stringify(payload, (_key, value: unknown) => {
    if (value === null || value === "") return undefined
    if (Array.isArray(value)) return value.length === 0 ? undefined : value
    if (typeof value === "object" && value !== null) {
      const entries = Object.entries(value).sort(([a], [b]) =>
        a.localeCompare(b)
      )
      return Object.fromEntries(entries)
    }
    return value
  })
}

/**
 * Track changes against the open view, and save, duplicate, or reset it.
 *
 * @param current - What the list shows now, in the shape a view stores.
 * @param saved - The same shape for the open view, or null with none open.
 * @param onReset - Put the list back to the open view's saved state.
 */
export function useSavedViewControls<QueryT, V extends SavedViewRead>({
  resource,
  workspaceId,
  lists,
  active,
  current,
  saved,
  onReset,
}: {
  resource: SavedViewResource
  workspaceId: string
  lists: SavedViewLists<V>
  active: ActiveSavedView<V>
  current: SavedViewPayload<QueryT>
  saved: SavedViewPayload<QueryT> | null
  onReset: () => void
}): SavedViewControls<V> {
  const { createView, updateView } = useSavedViewMutations<QueryT>(
    resource,
    workspaceId
  )
  const { view, selectView } = active
  const isModified = useMemo(
    () => saved !== null && payloadKey(current) !== payloadKey(saved),
    [current, saved]
  )

  const save = useCallback(async () => {
    if (!view || view.kind !== "custom" || !view.can_edit) return
    await updateView.mutateAsync({ viewId: view.id, requestBody: current })
  }, [view, updateView, current])

  const saveAsNew = useCallback(
    async (name: string, visibility: ViewVisibility) => {
      const created = await createView.mutateAsync({
        name,
        visibility,
        ...current,
      })
      selectView(created.id)
    },
    [createView, current, selectView]
  )

  return {
    active,
    lists,
    isModified,
    save,
    saveAsNew,
    reset: onReset,
    isSaving: createView.isPending || updateView.isPending,
  }
}
