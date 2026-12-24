"use client"

import { ArrowUpRight, InfoIcon } from "lucide-react"
import Link from "next/link"
import type { SlackChannelBotUdfAuthRead } from "@/client"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"

/** Human-readable label for the selected Slack channel bot. */
export function slackChannelBotAuthLabel(
  auth: SlackChannelBotUdfAuthRead
): string {
  const appLabel =
    auth.app_owner === "platform" ? "Tracecat Slack app" : "Custom Slack app"
  return auth.agent_name ? `${appLabel} (${auth.agent_name})` : appLabel
}

/** Notice shown in Slack credential dialogs when default-env auth uses a channel bot. */
export function SlackChannelBotAuthAlert({
  workspaceId,
  auth,
}: {
  workspaceId: string
  auth: SlackChannelBotUdfAuthRead
}) {
  if (!auth.is_active) {
    return null
  }
  const botLabel = slackChannelBotAuthLabel(auth)
  return (
    <Alert>
      <InfoIcon className="size-4" />
      <AlertTitle>Default environment set via Slack channel bot</AlertTitle>
      <AlertDescription className="space-y-1.5">
        <p>
          Default-environment Slack UDFs currently use{" "}
          <span className="font-medium text-foreground">{botLabel}</span>, which
          takes precedence over the default{" "}
          <code className="font-mono text-[11px]">slack</code> secret.
          Non-default environments still use workspace secrets.
        </p>
        <Link
          href={`/workspaces/${workspaceId}/agents/channels`}
          className="inline-flex items-center gap-1 text-xs font-medium text-foreground underline underline-offset-4 hover:text-foreground/80"
        >
          Manage in Channels
          <ArrowUpRight className="size-3.5" />
        </Link>
      </AlertDescription>
    </Alert>
  )
}
