"use client"

import {
  type EvidenceLevel,
  type HypothesisCardCreate,
  type HypothesisCardRead,
  type HypothesisCardSource,
  type HypothesisCardUpdate,
  hypothesisCardsCreateHypothesisCard,
  hypothesisCardsDeleteHypothesisCard,
  hypothesisCardsListHypothesisCards,
  hypothesisCardsListMitreAttack,
  hypothesisCardsUpdateHypothesisCard,
  type MitreCatalogRead,
  type MitreTactic,
  type Page_HypothesisCardRead_,
} from "@/client"
import type { TracecatApiError } from "@/lib/errors"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

/** Filters of the known hypotheses list. */
export interface HypothesisCardFilters {
  search?: string | null
  mitreTactic?: MitreTactic | null
  mitreTechnique?: string | null
  level?: EvidenceLevel | null
  source?: HypothesisCardSource | null
  enabled?: boolean | null
}

const HYPOTHESIS_CARDS_KEY = "hypothesis-cards"

/** One page of the workspace's known hypotheses. */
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
  const level = filters?.level ?? null
  const source = filters?.source ?? null
  const enabledFilter = filters?.enabled ?? null
  const {
    data: cardsPage,
    isLoading: cardsIsLoading,
    error: cardsError,
  } = useQuery<Page_HypothesisCardRead_, TracecatApiError>({
    queryKey: [
      HYPOTHESIS_CARDS_KEY,
      workspaceId,
      search,
      mitreTactic,
      mitreTechnique,
      level,
      source,
      enabledFilter,
      limit,
      cursor,
    ],
    queryFn: () =>
      hypothesisCardsListHypothesisCards({
        workspaceId,
        search,
        mitreTactic,
        mitreTechnique,
        level,
        source,
        enabled: enabledFilter,
        limit,
        cursor,
      }),
    enabled: enabled && Boolean(workspaceId),
    placeholderData: (previous) => previous,
    meta: { suppressErrorToast: true },
  })
  return { cardsPage, cardsIsLoading, cardsError }
}

/** The MITRE ATT&CK tactics and parent techniques bundled with the server. */
export function useMitreCatalog(workspaceId: string, enabled = true) {
  const {
    data: mitreCatalog,
    isLoading: mitreCatalogIsLoading,
    error: mitreCatalogError,
  } = useQuery<MitreCatalogRead, TracecatApiError>({
    queryKey: ["mitre-attack", workspaceId],
    queryFn: () => hypothesisCardsListMitreAttack({ workspaceId }),
    enabled: enabled && Boolean(workspaceId),
    staleTime: Number.POSITIVE_INFINITY,
    meta: { suppressErrorToast: true },
  })
  return { mitreCatalog, mitreCatalogIsLoading, mitreCatalogError }
}

/** Create, update, and delete mutations for known hypotheses. */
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
