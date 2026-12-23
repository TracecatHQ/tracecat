"use client"

import { BellIcon, BellOffIcon } from "lucide-react"
import { Button } from "@/components/ui/button"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import {
  type SubscribableResource,
  useMySubscription,
  useSetMySubscription,
  useSubscribers,
} from "@/hooks/use-subscription"

/** Describe how many users follow a resource. */
export function describeSubscribers(count: number, hasMore: boolean): string {
  if (count === 0) {
    return "No one is subscribed yet"
  }
  const total = hasMore ? `${count}+` : count.toString()
  return `${total} subscriber${count === 1 && !hasMore ? "" : "s"}`
}

/**
 * Subscribe to, or mute, a case, workflow or agent preset.
 *
 * Muting stops notifications sent to the resource's subscribers and keeps
 * automatic subscriptions from turning back on.
 */
export function SubscribeToggle(resource: SubscribableResource) {
  const { data: mine, isLoading } = useMySubscription(resource)
  const { data: subscribers } = useSubscribers(resource)
  const { mutate: setState, isPending } = useSetMySubscription(resource)
  const subscribed = mine?.state === "subscribed"
  const summary = describeSubscribers(
    subscribers?.items.length ?? 0,
    subscribers?.has_more ?? false
  )

  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          size="sm"
          variant="outline"
          className="h-7 gap-1.5 text-xs"
          disabled={isLoading || isPending}
          onClick={() => setState(subscribed ? "muted" : "subscribed")}
        >
          {subscribed ? (
            <BellOffIcon className="size-3.5" />
          ) : (
            <BellIcon className="size-3.5" />
          )}
          {subscribed ? "Mute" : "Subscribe"}
        </Button>
      </TooltipTrigger>
      <TooltipContent side="bottom">{summary}</TooltipContent>
    </Tooltip>
  )
}
