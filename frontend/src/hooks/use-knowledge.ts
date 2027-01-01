"use client"

import {
  type HypothesisCardCreate,
  type HypothesisCardLevel,
  type HypothesisCardPage,
  type HypothesisCardRead,
  type HypothesisCardSource,
  type HypothesisCardUpdate,
  type HypothesisKind,
  hypothesisCardsCreateHypothesisCard,
  hypothesisCardsDeleteHypothesisCard,
  hypothesisCardsGetHypothesisCard,
  hypothesisCardsListHypothesisCards,
  hypothesisCardsUpdateHypothesisCard,
  type MitreTactic,
} from "@/client"
import type { TracecatApiError } from "@/lib/errors"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

/** Filters for the workspace's knowledge entries list. */
export interface HypothesisCardFilters {
  search?: string | null
  mitreTactic?: MitreTactic | null
  mitreTechnique?: string | null
  kind?: HypothesisKind | null
  level?: HypothesisCardLevel | null
  source?: HypothesisCardSource | null
}

const HYPOTHESIS_CARDS_KEY = "hypothesis-cards"

/** One cursor-paginated page of the workspace's knowledge entries. */
export function useHypothesisCards({
  workspaceId,
  filters,
  limit,
  cursor = null,
  enabled = true,
}: {
  workspaceId: string
  filters?: HypothesisCardFilters
  limit: number
  cursor?: string | null
  enabled?: boolean
}) {
  const search = filters?.search?.trim() || null
  const mitreTactic = filters?.mitreTactic ?? null
  const mitreTechnique = filters?.mitreTechnique ?? null
  const kind = filters?.kind ?? null
  const level = filters?.level ?? null
  const source = filters?.source ?? null
  const {
    data: cardsPage,
    isLoading: cardsIsLoading,
    error: cardsError,
  } = useQuery<HypothesisCardPage, TracecatApiError>({
    queryKey: [
      HYPOTHESIS_CARDS_KEY,
      workspaceId,
      search,
      mitreTactic,
      mitreTechnique,
      kind,
      level,
      source,
      limit,
      cursor,
    ],
    queryFn: () =>
      hypothesisCardsListHypothesisCards({
        workspaceId,
        search,
        mitreTactic,
        mitreTechnique,
        kind,
        level,
        source,
        limit,
        cursor,
      }),
    enabled: enabled && Boolean(workspaceId),
    placeholderData: (previous) => previous,
    meta: { suppressErrorToast: true },
  })
  return { cardsPage, cardsIsLoading, cardsError }
}

/** Fetches a single knowledge entry by ID or slug when deep-linked. */
export function useHypothesisCard({
  workspaceId,
  cardId,
  enabled = true,
}: {
  workspaceId: string
  cardId: string | null
  enabled?: boolean
}) {
  const {
    data: card,
    isLoading: cardIsLoading,
    error: cardError,
  } = useQuery<HypothesisCardRead, TracecatApiError>({
    queryKey: [HYPOTHESIS_CARDS_KEY, workspaceId, "detail", cardId],
    queryFn: () =>
      hypothesisCardsGetHypothesisCard({
        workspaceId,
        cardId: cardId ?? "",
      }),
    enabled: enabled && Boolean(workspaceId) && Boolean(cardId),
    meta: { suppressErrorToast: true },
  })
  return { card, cardIsLoading, cardError }
}

/** Create, update, and delete mutations for custom knowledge entries. */
export function useHypothesisCardMutations(workspaceId: string) {
  const queryClient = useQueryClient()
  const invalidate = () =>
    queryClient.invalidateQueries({
      queryKey: [HYPOTHESIS_CARDS_KEY, workspaceId],
    })

  const { mutateAsync: createCard, isPending: isCreating } = useMutation<
    HypothesisCardRead,
    TracecatApiError,
    HypothesisCardCreate
  >({
    mutationFn: (requestBody) =>
      hypothesisCardsCreateHypothesisCard({ workspaceId, requestBody }),
    onSuccess: invalidate,
  })

  const { mutateAsync: updateCard, isPending: isUpdating } = useMutation<
    HypothesisCardRead,
    TracecatApiError,
    { cardId: string; requestBody: HypothesisCardUpdate }
  >({
    mutationFn: ({ cardId, requestBody }) =>
      hypothesisCardsUpdateHypothesisCard({ workspaceId, cardId, requestBody }),
    onSuccess: invalidate,
  })

  const { mutateAsync: deleteCard, isPending: isDeleting } = useMutation<
    void,
    TracecatApiError,
    string
  >({
    mutationFn: (cardId) =>
      hypothesisCardsDeleteHypothesisCard({ workspaceId, cardId }),
    onSuccess: invalidate,
  })

  return {
    createCard,
    updateCard,
    deleteCard,
    isCreating,
    isUpdating,
    isDeleting,
  }
}
