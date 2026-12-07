"use client"

import {
  type ApiError,
  type TableSchemaEventRead,
  type TableSchemaEventsRead,
  tablesListTableSchemaEvents,
  type UserRead,
} from "@/client"
import { retryHandler } from "@/lib/errors"
import { useInfiniteQuery } from "@/lib/query"

const PAGE_SIZE = 50
const EMPTY_ITEMS: readonly TableSchemaEventRead[] = []
const EMPTY_USERS: readonly UserRead[] = []

/** A table's schema history, newest first, with its load-more controls. */
export interface TableSchemaEvents {
  items: readonly TableSchemaEventRead[]
  users: readonly UserRead[]
  isLoading: boolean
  error: ApiError | null
  hasNextPage: boolean
  isFetchingNextPage: boolean
  fetchNextPage: () => void
}

/**
 * Lists a table's schema changes (table and column creates, updates and
 * deletes), newest first, one page at a time, with the people their actors
 * name. Failures render inline, so they raise no toast.
 */
export function useTableSchemaEvents({
  workspaceId,
  tableId,
}: {
  workspaceId: string
  tableId: string
}): TableSchemaEvents {
  const query = useInfiniteQuery<
    TableSchemaEventsRead,
    ApiError,
    { pages: TableSchemaEventsRead[] },
    readonly unknown[],
    string | null
  >({
    // Under ["tables", workspaceId], so table and column changes refresh it.
    queryKey: ["tables", workspaceId, tableId, "schema-events"],
    queryFn: ({ pageParam }) =>
      tablesListTableSchemaEvents({
        workspaceId,
        tableId,
        limit: PAGE_SIZE,
        cursor: pageParam,
      }),
    initialPageParam: null,
    getNextPageParam: (page) =>
      page.has_more ? (page.next_cursor ?? undefined) : undefined,
    enabled: Boolean(workspaceId && tableId),
    retry: retryHandler,
    meta: { suppressErrorToast: true },
  })
  const pages = query.data?.pages
  return {
    items: pages?.flatMap((page) => page.items) ?? EMPTY_ITEMS,
    users: pages?.flatMap((page) => page.users ?? []) ?? EMPTY_USERS,
    isLoading: query.isLoading,
    error: query.error,
    hasNextPage: query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    fetchNextPage: () => void query.fetchNextPage(),
  }
}
