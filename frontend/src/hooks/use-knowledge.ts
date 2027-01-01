"use client"

import {
  type KnowledgeEntryCasePage,
  type KnowledgeEntryCreate,
  type KnowledgeEntryPage,
  type KnowledgeEntryRead,
  type KnowledgeEntryUpdate,
  type KnowledgeKind,
  type KnowledgeSignal,
  type KnowledgeSource,
  type KnowledgeStatus,
  knowledgeCreateKnowledgeEntry,
  knowledgeDeleteKnowledgeEntry,
  knowledgeGetKnowledgeEntry,
  knowledgeListKnowledgeEntries,
  knowledgeListKnowledgeEntryCases,
  knowledgeUpdateKnowledgeEntry,
} from "@/client"
import type { TracecatApiError } from "@/lib/errors"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

/** Filters for the workspace's knowledge list. */
export interface KnowledgeFilters {
  search?: string | null
  kind?: KnowledgeKind | null
  signal?: KnowledgeSignal | null
  source?: KnowledgeSource | null
  status?: KnowledgeStatus | null
}

const KNOWLEDGE_KEY = "knowledge"

/** One cursor-paginated page of the workspace's knowledge entries. */
export function useKnowledgeEntries({
  workspaceId,
  filters,
  limit,
  cursor = null,
  enabled = true,
}: {
  workspaceId: string
  filters?: KnowledgeFilters
  limit: number
  cursor?: string | null
  enabled?: boolean
}) {
  const params = {
    search: filters?.search?.trim() || null,
    kind: filters?.kind ?? null,
    signal: filters?.signal ?? null,
    source: filters?.source ?? null,
    status: filters?.status ?? null,
    limit,
    cursor,
  }
  const {
    data: entriesPage,
    isLoading: entriesIsLoading,
    error: entriesError,
  } = useQuery<KnowledgeEntryPage, TracecatApiError>({
    queryKey: [KNOWLEDGE_KEY, workspaceId, "list", params],
    queryFn: () => knowledgeListKnowledgeEntries({ workspaceId, ...params }),
    enabled: enabled && Boolean(workspaceId),
    placeholderData: (previous) => previous,
    meta: { suppressErrorToast: true },
  })
  return { entriesPage, entriesIsLoading, entriesError }
}

/** Fetches one knowledge entry, for a link or a search result that names it. */
export function useKnowledgeEntry({
  workspaceId,
  entryId,
  enabled = true,
}: {
  workspaceId: string
  entryId: string | null
  enabled?: boolean
}) {
  const {
    data: entry,
    isLoading: entryIsLoading,
    error: entryError,
  } = useQuery<KnowledgeEntryRead, TracecatApiError>({
    queryKey: [KNOWLEDGE_KEY, workspaceId, "detail", entryId],
    queryFn: () =>
      knowledgeGetKnowledgeEntry({ workspaceId, entryId: entryId ?? "" }),
    enabled: enabled && Boolean(workspaceId) && Boolean(entryId),
    meta: { suppressErrorToast: true },
  })
  return { entry, entryIsLoading, entryError }
}

/** The newest cases whose triage followed an entry. */
export function useKnowledgeEntryCases({
  workspaceId,
  entryId,
  limit,
  enabled = true,
}: {
  workspaceId: string
  entryId: string
  limit: number
  enabled?: boolean
}) {
  const {
    data: casesPage,
    isLoading: casesIsLoading,
    error: casesError,
  } = useQuery<KnowledgeEntryCasePage, TracecatApiError>({
    queryKey: [KNOWLEDGE_KEY, workspaceId, "cases", entryId, limit],
    queryFn: () =>
      knowledgeListKnowledgeEntryCases({ workspaceId, entryId, limit }),
    enabled: enabled && Boolean(workspaceId),
    meta: { suppressErrorToast: true },
  })
  return { casesPage, casesIsLoading, casesError }
}

/** Create, update, and delete mutations for custom knowledge entries. */
export function useKnowledgeMutations(workspaceId: string) {
  const queryClient = useQueryClient()
  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: [KNOWLEDGE_KEY, workspaceId] })

  const { mutateAsync: createEntry, isPending: isCreating } = useMutation<
    KnowledgeEntryRead,
    TracecatApiError,
    KnowledgeEntryCreate
  >({
    mutationFn: (requestBody) =>
      knowledgeCreateKnowledgeEntry({ workspaceId, requestBody }),
    onSuccess: invalidate,
    meta: { suppressErrorToast: true },
  })

  const { mutateAsync: updateEntry, isPending: isUpdating } = useMutation<
    KnowledgeEntryRead,
    TracecatApiError,
    { entryId: string; requestBody: KnowledgeEntryUpdate }
  >({
    mutationFn: ({ entryId, requestBody }) =>
      knowledgeUpdateKnowledgeEntry({ workspaceId, entryId, requestBody }),
    onSuccess: invalidate,
    meta: { suppressErrorToast: true },
  })

  const { mutateAsync: deleteEntry, isPending: isDeleting } = useMutation<
    void,
    TracecatApiError,
    string
  >({
    mutationFn: (entryId) =>
      knowledgeDeleteKnowledgeEntry({ workspaceId, entryId }),
    onSuccess: invalidate,
    meta: { suppressErrorToast: true },
  })

  return {
    createEntry,
    updateEntry,
    deleteEntry,
    isCreating,
    isUpdating,
    isDeleting,
  }
}
