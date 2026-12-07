"use client"

import {
  type TableSchemaEventRead,
  tablesListTableSchemaEvents,
} from "@/client"
import { retryHandler, type TracecatApiError } from "@/lib/errors"
import { useInfiniteQuery } from "@/lib/query"

const PAGE_SIZE = 50

/** A table's schema history, newest first, with its load-more controls. */
export interface TableSchemaEvents {
  events: TableSchemaEventRead[]
  isLoading: boolean
  error: TracecatApiError | null
  hasNextPage: boolean
  isFetchingNextPage: boolean
  fetchNextPage: () => void
}

/**
 * Lists a table's schema changes (table and column creates, renames, type
 * and setting changes, deletes), newest first, one page at a time.
 */
export function useTableSchemaEvents(
  workspaceId: string,
  tableId: string | undefined,
  { enabled = true }: { enabled?: boolean } = {}
): TableSchemaEvents {
  const query = useInfiniteQuery({
    queryKey: ["tables", workspaceId, tableId, "schema-events"],
    queryFn: async ({ pageParam }) =>
      await tablesListTableSchemaEvents({
        workspaceId,
        tableId: tableId ?? "",
        limit: PAGE_SIZE,
        cursor: pageParam,
      }),
    initialPageParam: null as string | null,
    getNextPageParam: (page) =>
      page.has_more ? (page.next_cursor ?? undefined) : undefined,
    enabled: enabled && Boolean(workspaceId && tableId),
    retry: retryHandler,
  })
  return {
    events: query.data?.pages.flatMap((page) => page.items) ?? [],
    isLoading: query.isLoading,
    error: query.error as TracecatApiError | null,
    hasNextPage: query.hasNextPage,
    isFetchingNextPage: query.isFetchingNextPage,
    fetchNextPage: () => void query.fetchNextPage(),
  }
}
