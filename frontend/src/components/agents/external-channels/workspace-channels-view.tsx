"use client"

import { useState } from "react"
import {
  AddChannelBotMenu,
  AddTracecatSheet,
  type ChannelBotChoice,
  CustomSlackAppSheet,
  NoChannelBots,
  type PlatformOption,
} from "@/components/agents/external-channels/add-channel-bot"
import { ChannelBotNotice } from "@/components/agents/external-channels/channel-bot-card"
import { ChannelBotManageSheet } from "@/components/agents/external-channels/channel-bot-manage-sheet"
import {
  CHANNEL_BOT_STATES,
  platformInstallState,
} from "@/components/agents/external-channels/channel-bot-utils"
import {
  buildChannelRows,
  isShownBot,
} from "@/components/agents/external-channels/workspace-channels-rows"
import { WorkspaceChannelsTable } from "@/components/agents/external-channels/workspace-channels-table"
import { useScopeCheck } from "@/components/auth/scope-guard"
import { EntitlementRequiredEmptyState } from "@/components/entitlement-required-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { PageToolbar, TablePage } from "@/components/page-toolbar"
import {
  useAllWorkspaceChannelRoutes,
  useChannelBotInstallResult,
  useChannelBotReadsAllowed,
  useChannelBotsBusy,
  usePlatformChannelBots,
  useSlackPlatformAppAvailable,
  useWorkspaceChannelBots,
} from "@/hooks/use-agent-channel-bots"
import { useAgentPresets } from "@/hooks/use-agent-presets"
import { useEntitlements } from "@/hooks/use-entitlements"
import { getApiErrorDetail, isEntitlementRequiredError } from "@/lib/errors"

/** What the right-hand sheet shows: a bot to manage, or a way to add one. */
type SheetTarget =
  | { kind: "manage"; botId: string }
  | { kind: ChannelBotChoice }

/** The workspace's Channels page: every bot's channels, with a side sheet to manage or add one. */
export function WorkspaceChannelsView({
  workspaceId,
}: {
  workspaceId: string
}) {
  const installFailure = useChannelBotInstallResult()
  const { slackPlatformAvailable, slackPlatformIsLoading, slackPlatformError } =
    useSlackPlatformAppAvailable(workspaceId)
  const { installs, installsError } = usePlatformChannelBots(
    workspaceId,
    "slack",
    slackPlatformAvailable
  )
  const { hasEntitlement } = useEntitlements()
  const canUpdateAgent = useScopeCheck("agent:update") === true
  const enabled = useChannelBotReadsAllowed()
  const { data: bots, error: botsError } = useWorkspaceChannelBots(
    workspaceId,
    enabled
  )
  const { presets } = useAgentPresets(workspaceId, { enabled })
  const { presets: chatPresets } = useAgentPresets(workspaceId, {
    enabled,
    useInChat: true,
  })
  const {
    data: routesPage,
    error: routesError,
    isLoading: routesLoading,
  } = useAllWorkspaceChannelRoutes(workspaceId, enabled)
  const [sheet, setSheet] = useState<SheetTarget | null>(null)
  const busy = useChannelBotsBusy(workspaceId)

  if (slackPlatformIsLoading) {
    return <CenteredSpinner />
  }

  const entitled = hasEntitlement("agent_channels_preview")
  const { install, state } = platformInstallState(installs)
  let platform: PlatformOption = slackPlatformError ? "failed" : "missing"
  // Tracecat is offered only once the install list says it isn't there yet.
  if (slackPlatformAvailable && installsError) {
    platform = "failed"
  } else if (slackPlatformAvailable && !installs) {
    platform = "checking"
  } else if (slackPlatformAvailable) {
    platform = CHANNEL_BOT_STATES[state].installed ? "installed" : "ready"
  }

  const shownBots = (bots ?? []).filter(isShownBot)
  const agentName = (id: string) =>
    presets?.find((preset) => preset.id === id)?.name ?? ""
  const rows = buildChannelRows(shownBots, routesPage?.items ?? [], agentName)
  const listingFailures = new Map(
    (routesPage?.listing_failures ?? []).map((f) => [f.bot_id, f] as const)
  )
  const managed =
    sheet?.kind === "manage"
      ? shownBots.find((bot) => bot.id === sheet.botId)
      : undefined

  let side = null
  if (managed) {
    side = (
      <ChannelBotManageSheet
        key={managed.id}
        workspaceId={workspaceId}
        bot={managed}
        rows={rows.filter((row) => row.bot.id === managed.id)}
        onClose={() => setSheet(null)}
      />
    )
  } else if (sheet?.kind === "tracecat") {
    side = (
      <AddTracecatSheet
        workspaceId={workspaceId}
        install={install}
        onClose={() => setSheet(null)}
      />
    )
  } else if (sheet?.kind === "custom") {
    side = (
      <CustomSlackAppSheet
        workspaceId={workspaceId}
        onClose={() => setSheet(null)}
      />
    )
  }

  // "Add bot" has no slot in the top bar, so it sits in the page toolbar.
  const toolbarActions =
    entitled && canUpdateAgent ? (
      <AddChannelBotMenu
        platform={platform}
        disabled={busy}
        onChoose={(kind) => setSheet({ kind })}
      />
    ) : null
  const showsTable = enabled && !botsError && shownBots.length > 0

  let table = null
  if (enabled && botsError) {
    table = (
      <p className="text-sm text-destructive">
        {getApiErrorDetail(botsError) ?? "Failed to load the workspace's bots."}
      </p>
    )
  } else if (enabled && bots && shownBots.length === 0) {
    table = (
      <>
        <p className="text-xs text-muted-foreground">
          Bots installed in this workspace and the agent that answers in each
          channel.
        </p>
        <NoChannelBots
          platform={platform}
          canUpdateAgent={canUpdateAgent}
          disabled={busy}
          onChoose={(kind) => setSheet({ kind })}
        />
      </>
    )
  } else if (showsTable) {
    table = (
      <WorkspaceChannelsTable
        workspaceId={workspaceId}
        bots={shownBots}
        rows={rows}
        chatAgents={chatPresets ?? []}
        agentName={agentName}
        routesLoading={routesLoading}
        routesError={routesError}
        routesLoaded={routesPage !== undefined}
        listingFailures={listingFailures}
        managingBotId={managed?.id ?? null}
        onManage={(botId) => setSheet({ kind: "manage", botId })}
        actions={toolbarActions}
      />
    )
  }

  const notices = (
    <>
      {installFailure === "slack_workspace_claimed" ? (
        <ChannelBotNotice title="Another Tracecat workspace has that Slack workspace">
          Ask its admin to disconnect it, or choose a different Slack workspace
          when you try again.
        </ChannelBotNotice>
      ) : null}
      {slackPlatformError ? (
        <p className="text-sm text-destructive">
          {getApiErrorDetail(slackPlatformError) ??
            "Failed to load Tracecat for Slack."}
        </p>
      ) : null}
      {entitled ? null : (
        <p className="text-sm text-muted-foreground">
          Tracecat for Slack is not available in this workspace.
        </p>
      )}
    </>
  )
  const hasNotices =
    installFailure === "slack_workspace_claimed" ||
    Boolean(slackPlatformError) ||
    !entitled

  if (
    isEntitlementRequiredError(botsError) ||
    isEntitlementRequiredError(slackPlatformError)
  ) {
    return (
      <EntitlementRequiredEmptyState description="Channels are unavailable on your current plan." />
    )
  }

  return (
    <div className="flex size-full">
      <div className="min-w-0 flex-1">
        <TablePage>
          {showsTable ? (
            <>
              {table}
              {hasNotices ? (
                <div className="space-y-3 px-3 py-2">{notices}</div>
              ) : null}
            </>
          ) : (
            <>
              {toolbarActions ? <PageToolbar actions={toolbarActions} /> : null}
              <div className="space-y-3 px-3 py-3">
                {notices}
                {table}
              </div>
            </>
          )}
        </TablePage>
      </div>
      {side}
    </div>
  )
}
