"use client"

import {
  type SessionPolicyRead,
  settingsGetSessionPolicy,
  settingsUpdateSessionPolicy,
} from "@/client"
import { toast } from "@/components/ui/use-toast"
import { getApiErrorDetail, type TracecatApiError } from "@/lib/errors"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

const SESSION_POLICY_QUERY_KEY = ["org-session-policy"]

/** Read and update the organization's maximum sign-in session length. */
export function useSessionPolicy() {
  const queryClient = useQueryClient()
  const { data: policy, isLoading } = useQuery<
    SessionPolicyRead,
    TracecatApiError
  >({
    queryKey: SESSION_POLICY_QUERY_KEY,
    queryFn: async () => await settingsGetSessionPolicy(),
  })
  const { mutateAsync: updatePolicy, isPending } = useMutation<
    SessionPolicyRead,
    TracecatApiError,
    number | null
  >({
    mutationFn: async (sessionMaxAgeSeconds) =>
      await settingsUpdateSessionPolicy({
        requestBody: { session_max_age_seconds: sessionMaxAgeSeconds },
      }),
    onSuccess: (result) => {
      queryClient.setQueryData(SESSION_POLICY_QUERY_KEY, result)
      toast({ title: "Session length updated" })
    },
    onError: (error) => {
      toast({
        title: "Failed to update session length",
        description: getApiErrorDetail(error) ?? "Please try again.",
        variant: "destructive",
      })
    },
  })
  return { policy, isLoading, updatePolicy, isPending }
}
