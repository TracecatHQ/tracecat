"use client"

import {
  type MySubscriptionRead,
  type NotificationResourceType,
  type SubscriptionState,
  subscriptionsGetMySubscription,
  subscriptionsListSubscribers,
  subscriptionsSetMySubscription,
} from "@/client"
import { useMutation, useQuery, useQueryClient } from "@/lib/query"

/** A resource that users can subscribe to. */
export interface SubscribableResource {
  workspaceId: string
  resourceType: NotificationResourceType
  resourceId: string
}

function subscriptionKey(resource: SubscribableResource) {
  return [
    "subscriptions",
    resource.workspaceId,
    resource.resourceType,
    resource.resourceId,
  ] as const
}

/** The requesting user's subscription to a resource. */
export function useMySubscription(resource: SubscribableResource) {
  return useQuery({
    queryKey: [...subscriptionKey(resource), "me"],
    queryFn: (): Promise<MySubscriptionRead> =>
      subscriptionsGetMySubscription(resource),
    enabled: Boolean(resource.workspaceId && resource.resourceId),
  })
}

/** The first page of users subscribed to a resource. */
export function useSubscribers(resource: SubscribableResource) {
  return useQuery({
    queryKey: [...subscriptionKey(resource), "subscribers"],
    queryFn: () => subscriptionsListSubscribers({ ...resource, limit: 20 }),
    enabled: Boolean(resource.workspaceId && resource.resourceId),
  })
}

/** Subscribe to, or mute, a resource as the requesting user. */
export function useSetMySubscription(resource: SubscribableResource) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (state: SubscriptionState) =>
      subscriptionsSetMySubscription({ ...resource, requestBody: { state } }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({
        queryKey: subscriptionKey(resource),
      })
    },
  })
}
