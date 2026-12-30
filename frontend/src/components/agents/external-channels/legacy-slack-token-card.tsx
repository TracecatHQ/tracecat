"use client"

import { CircleCheck } from "lucide-react"
import type { AgentChannelTokenRead } from "@/client"
import { ChannelBotHeader } from "@/components/agents/external-channels/channel-bot-card"
import {
  EndpointField,
  StatusLabel,
} from "@/components/agents/external-channels/channel-bot-fields"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { ConfirmationDialog } from "@/components/confirmation-dialog"
import { Button } from "@/components/ui/button"
import {
  useDeleteAgentChannelToken,
  useRotateAgentChannelToken,
  useUpdateAgentChannelToken,
} from "@/hooks/use-agent-channels"

/** Management card for an active legacy Slack token while channel bots preview is on. */
export function LegacySlackTokenCard({
  workspaceId,
  token,
}: {
  workspaceId: string
  token: AgentChannelTokenRead
}) {
  const canUpdate = useScopeCheck("agent:update") === true
  const { rotateChannelToken, rotateChannelTokenIsPending } =
    useRotateAgentChannelToken(workspaceId)
  const { updateChannelToken, updateChannelTokenIsPending } =
    useUpdateAgentChannelToken(workspaceId)
  const { deleteChannelToken, deleteChannelTokenIsPending } =
    useDeleteAgentChannelToken(workspaceId)

  const disabled =
    !canUpdate ||
    rotateChannelTokenIsPending ||
    updateChannelTokenIsPending ||
    deleteChannelTokenIsPending

  return (
    <div
      role="group"
      aria-label="Legacy Slack connection"
      className="rounded-md border"
    >
      <ChannelBotHeader
        providerId="slack"
        title="Legacy Slack connection"
        description="Answers through this agent's existing Slack app."
        status={<StatusLabel icon={CircleCheck}>Active</StatusLabel>}
      >
        <ConfirmationDialog
          title="Deactivate legacy Slack connection?"
          description="This agent stops answering through the legacy Slack token."
          onConfirm={() =>
            void updateChannelToken({
              tokenId: token.id,
              requestBody: { is_active: false },
            }).catch(() => undefined)
          }
        >
          <Button type="button" size="sm" variant="outline" disabled={disabled}>
            Deactivate
          </Button>
        </ConfirmationDialog>
      </ChannelBotHeader>
      <div className="space-y-3 px-4 pb-4">
        <p className="text-xs text-muted-foreground">
          <span className="font-semibold text-foreground">
            Upgrade to channel bots
          </span>{" "}
          Connect a bot below, then deactivate this connection.
        </p>
        <EndpointField
          label="Endpoint URL"
          value={token.endpoint_url}
          provider="slack"
        />
        <div className="flex items-center gap-4 text-xs">
          <Button
            type="button"
            size="sm"
            variant="link"
            className="h-auto px-0 text-xs text-muted-foreground"
            onClick={() =>
              void rotateChannelToken({ tokenId: token.id }).catch(
                () => undefined
              )
            }
            disabled={disabled}
          >
            Rotate endpoint
          </Button>
          <ConfirmationDialog
            title="Disconnect legacy Slack connection?"
            description="The legacy Slack token and its stored credentials are permanently deleted."
            onConfirm={() =>
              void deleteChannelToken({ tokenId: token.id }).catch(
                () => undefined
              )
            }
          >
            <Button
              type="button"
              size="sm"
              variant="link"
              className="h-auto px-0 text-xs text-destructive hover:text-destructive"
              disabled={disabled}
            >
              Disconnect
            </Button>
          </ConfirmationDialog>
        </div>
      </div>
    </div>
  )
}
