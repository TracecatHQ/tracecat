"use client"

import {
  type ApiError,
  type CaseTypeCreate,
  type CaseTypeRead,
  type CaseTypeReadMinimal,
  type CaseTypeUpdate,
  caseTypesCreateCaseType,
  caseTypesDeleteCaseType,
  caseTypesGetCaseType,
  caseTypesListCaseTypes,
  caseTypesUpdateCaseType,
} from "@/client"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

const CASE_TYPES_PAGE_SIZE = 200

/** Query key prefix shared by every case type query in a workspace. */
export function caseTypesQueryKey(workspaceId: string) {
  return ["case-types", workspaceId] as const
}

/** Every case type in the workspace. Fetches nothing while `enabled` is false. */
export function useCaseTypes(workspaceId: string, enabled = true) {
  const { data, isLoading, error } = useQuery<CaseTypeReadMinimal[], ApiError>({
    queryKey: [...caseTypesQueryKey(workspaceId), "all"],
    queryFn: async () => {
      const items: CaseTypeReadMinimal[] = []
      let cursor: string | null | undefined
      do {
        const page = await caseTypesListCaseTypes({
          workspaceId,
          limit: CASE_TYPES_PAGE_SIZE,
          cursor,
        })
        items.push(...page.items)
        cursor = page.next_cursor
      } while (cursor)
      return items
    },
    enabled: enabled && Boolean(workspaceId),
  })
  return {
    caseTypes: data,
    caseTypesIsLoading: isLoading,
    caseTypesError: error,
  }
}

/** The latest version of one case type, or nothing while `ref` is null. */
export function useCaseType(workspaceId: string, ref: string | null) {
  const { data, isLoading, error } = useQuery<CaseTypeRead, ApiError>({
    queryKey: [...caseTypesQueryKey(workspaceId), "detail", ref],
    queryFn: async () =>
      await caseTypesGetCaseType({ workspaceId, ref: ref ?? "" }),
    enabled: Boolean(workspaceId) && ref !== null,
  })
  return { caseType: data, caseTypeIsLoading: isLoading, caseTypeError: error }
}

/** Create, update, and delete mutations for case types. Callers handle errors. */
export function useCaseTypeMutations(workspaceId: string) {
  const queryClient = useQueryClient()
  const invalidate = () =>
    queryClient.invalidateQueries({ queryKey: caseTypesQueryKey(workspaceId) })

  const createCaseType = useMutation<CaseTypeRead, ApiError, CaseTypeCreate>({
    mutationFn: async (requestBody) =>
      await caseTypesCreateCaseType({ workspaceId, requestBody }),
    onSuccess: invalidate,
  })
  const updateCaseType = useMutation<
    CaseTypeRead,
    ApiError,
    { ref: string; requestBody: CaseTypeUpdate }
  >({
    mutationFn: async ({ ref, requestBody }) =>
      await caseTypesUpdateCaseType({ workspaceId, ref, requestBody }),
    onSuccess: invalidate,
  })
  const deleteCaseType = useMutation<void, ApiError, string>({
    mutationFn: async (ref) =>
      await caseTypesDeleteCaseType({ workspaceId, ref }),
    onSuccess: invalidate,
  })
  return { createCaseType, updateCaseType, deleteCaseType }
}
