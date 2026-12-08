"use client"

import { KeyRoundIcon, PlugZapIcon, SlidersHorizontalIcon } from "lucide-react"
import Link from "next/link"
import { useMemo, useState } from "react"
import type { MCPIntegrationRead, RegistryActionReadMinimal } from "@/client"
import { PromptInputButton } from "@/components/ai-elements/prompt-input"
import { ToolPickerDialog } from "@/components/tools/tool-picker-dialog"
import {
  buildToolIndex,
  type ToolIndex,
  type ToolSelectionValue,
} from "@/lib/agent-preset-tools"
import { isAgentToolSelectable } from "@/lib/agent-tools"
import type { ChatSurface } from "@/types/chat-surface"

interface ChatToolsPickerProps {
  registryActions: RegistryActionReadMinimal[]
  selectedTools: string[]
  onToolsChange: (next: string[]) => void
  mcpIntegrations: MCPIntegrationRead[]
  selectedMcpIntegrations: string[]
  onMcpChange: (next: string[]) => void
  mcpEnabled?: boolean
  disabled?: boolean
  /** Selects which chat surface-specific default capabilities are read-only. */
  surface?: ChatSurface
  /**
   * Whether the organization has Forms (flag and entitlement). The form
   * tools join the workspace chat defaults only then.
   */
  formsEnabled?: boolean
  /**
   * Actions missing a required credential or OAuth integration in this
   * workspace. They are not offered until set up. Unknown while loading.
   */
  unconfiguredActions?: ReadonlySet<string>
  /** Link to the workspace MCP servers page, shown in the picker footer. */
  mcpIntegrationsHref?: string
  /** Link to the workspace credentials page, shown in the picker footer. */
  credentialsHref?: string
}

type CapabilityGroup = {
  id: string
  label: string
  tools: string[]
}

/**
 * Maximum number of extra tools (and, separately, MCP integrations) that can be
 * attached to a single chat session. Mirrors `max_length=50` on
 * `AgentSessionCreate`/`AgentSessionUpdate` in
 * `tracecat/agent/session/schemas.py` and the matching `ChatCreate`/`ChatUpdate`
 * limits in `tracecat/chat/schemas.py`. Keep in sync with the backend so the
 * picker blocks overflow before the API rejects it with a 422.
 */
export const MAX_SELECTABLE_TOOLS = 50

/**
 * Always-on workspace chat capabilities, grouped for display. Mirrors
 * `WORKSPACE_CHAT_DEFAULT_TOOLS` in `tracecat/chat/tools.py` — keep in sync when
 * the backend default tool set changes. The picker footer names them so users
 * can see what the agent can already do before adding anything.
 *
 * Exported so `chat-tools-picker.test.tsx` can pin the tool set and fail loudly
 * if it drifts from the backend defaults.
 */
export const DEFAULT_CAPABILITY_GROUPS: CapabilityGroup[] = [
  {
    id: "cases",
    label: "Cases",
    tools: [
      "core.cases.create_case",
      "core.cases.update_case",
      "core.cases.delete_case",
      "core.cases.list_cases",
      "core.cases.get_case",
      "core.cases.search_cases",
      "core.cases.aggregate_cases",
    ],
  },
  {
    id: "tables",
    label: "Tables",
    tools: [
      "core.table.list_tables",
      "core.table.get_table_metadata",
      "core.table.create_table",
      "core.table.update_table",
      "core.table.create_column",
      "core.table.update_column",
      "core.table.delete_column",
      "core.table.lookup",
      "core.table.lookup_many",
      "core.table.is_in",
      "core.table.search_rows",
      "core.table.aggregate_rows",
      "core.table.insert_row",
      "core.table.insert_rows",
      "core.table.update_row",
      "core.table.delete_row",
      "core.table.download",
    ],
  },
  {
    id: "workflows",
    label: "Workflows",
    tools: [
      "core.workflow.create_workflow",
      "core.workflow.get_workflow",
      "core.workflow.edit_workflow",
      "core.workflow.get_authoring_context",
      "core.workflow.get_webhook",
      "core.workflow.update_webhook",
      "core.workflow.get_case_trigger",
      "core.workflow.update_case_trigger",
      "core.workflow.publish",
      "core.workflow.run",
      "core.workflow.execute",
      "core.workflow.list_executions",
      "core.workflow.get_status",
    ],
  },
  {
    id: "presets",
    label: "Agent presets",
    tools: [
      "ai.agent.create_preset",
      "ai.agent.get_preset",
      "ai.agent.list_presets",
      "ai.agent.update_preset",
    ],
  },
]

/**
 * Form authoring capability. Mirrors `WORKSPACE_CHAT_FORMS_TOOLS` in
 * `tracecat/chat/tools.py`, which the backend appends to the workspace chat
 * defaults only for an organization with the forms flag and entitlement. Kept
 * out of {@link DEFAULT_CAPABILITY_GROUPS} for the same reason.
 */
const FORMS_CAPABILITY_GROUP: CapabilityGroup = {
  id: "forms",
  label: "Forms",
  tools: [
    "core.forms.list_forms",
    "core.forms.get_form",
    "core.forms.update_form",
  ],
}

const UNAVAILABLE_GROUP = "No longer available"

/** A registry row for a selected tool the registry no longer lists. */
function unavailableAction(action: string): RegistryActionReadMinimal {
  return {
    id: action,
    name: action,
    action,
    namespace: "unavailable",
    type: "udf",
    origin: "",
    default_title: action,
    display_group: UNAVAILABLE_GROUP,
    description: "This tool is no longer available.",
  }
}

/** An MCP row for a selected integration the workspace no longer has. */
function unavailableIntegration(id: string): MCPIntegrationRead {
  return {
    id,
    workspace_id: "",
    name: id,
    description: "This MCP integration is no longer available.",
    slug: `unavailable-${id}`,
    server_type: "http",
    server_uri: null,
    auth_type: "NONE",
    oauth_integration_id: null,
    state: "error",
    stdio_command: null,
    stdio_args: null,
    timeout: null,
    created_at: "",
    updated_at: "",
  }
}

/**
 * The tools a chat can add: connected registry actions and MCP integrations,
 * minus the surface's always-on defaults. Selected tools stay listed even when
 * they lost their credentials or left the registry, so they can be removed.
 */
export function buildChatToolIndex({
  registryActions,
  selectedTools,
  mcpIntegrations,
  selectedMcpIntegrations,
  mcpEnabled,
  defaultTools,
  formsEnabled,
  unconfiguredActions,
}: {
  registryActions: RegistryActionReadMinimal[]
  selectedTools: string[]
  mcpIntegrations: MCPIntegrationRead[]
  selectedMcpIntegrations: string[]
  mcpEnabled: boolean
  defaultTools: ReadonlySet<string>
  formsEnabled: boolean
  unconfiguredActions?: ReadonlySet<string>
}): ToolIndex {
  const selected = new Set(selectedTools)
  const listed = new Set<string>()
  const actions: RegistryActionReadMinimal[] = []
  for (const action of registryActions) {
    const key = action.action
    if (listed.has(key)) continue
    // Without Forms the backend rejects a turn that names a form tool.
    const offered =
      isAgentToolSelectable(key) &&
      (formsEnabled || !key.startsWith("core.forms.")) &&
      !defaultTools.has(key) &&
      !unconfiguredActions?.has(key)
    if (offered) {
      actions.push(action)
      listed.add(key)
    } else if (selected.has(key)) {
      actions.push({
        ...action,
        description: unconfiguredActions?.has(key)
          ? "Credentials are not set up. Add them or remove this tool."
          : "This tool is no longer available.",
      })
      listed.add(key)
    }
  }
  for (const key of selectedTools) {
    if (!listed.has(key)) {
      actions.push(unavailableAction(key))
      listed.add(key)
    }
  }
  const integrations: MCPIntegrationRead[] = []
  if (mcpEnabled) {
    const selectedIntegrations = new Set(selectedMcpIntegrations)
    const listedIntegrations = new Set<string>()
    for (const integration of mcpIntegrations) {
      if (integration.state === "connected") {
        integrations.push(integration)
        listedIntegrations.add(integration.id)
      } else if (selectedIntegrations.has(integration.id)) {
        integrations.push({
          ...integration,
          description:
            "This MCP integration is not connected. Reconnect it or remove it.",
        })
        listedIntegrations.add(integration.id)
      }
    }
    for (const id of selectedMcpIntegrations) {
      if (!listedIntegrations.has(id)) {
        integrations.push(unavailableIntegration(id))
      }
    }
  }
  return buildToolIndex(actions, integrations, { filterAgentTools: false })
}

/** Names the always-on capability groups, for the picker footer. */
function defaultsLabel(groups: CapabilityGroup[]): string {
  const labels = groups.map((group) => group.label.toLowerCase())
  if (labels.length < 2) return `${labels.join("")} tools are always on`
  return `${labels.slice(0, -1).join(", ")}, and ${labels.at(-1)} tools are always on`
}

/**
 * Opens the agent preset tool picker for a chat session, offering only the
 * registry tools and MCP integrations the workspace has set up. Tracecat
 * platform defaults are always on and merged at runtime, so they are not
 * listed as additions.
 */
export function ChatToolsPicker({
  registryActions,
  selectedTools,
  onToolsChange,
  mcpIntegrations,
  selectedMcpIntegrations,
  onMcpChange,
  mcpEnabled = true,
  disabled = false,
  surface = "regular",
  formsEnabled = false,
  unconfiguredActions,
  mcpIntegrationsHref,
  credentialsHref,
}: ChatToolsPickerProps) {
  const [open, setOpen] = useState(false)
  const isWorkspaceChat = surface === "workspace-chat"
  const capabilityGroups = useMemo(() => {
    if (!isWorkspaceChat) {
      return []
    }
    return formsEnabled
      ? [...DEFAULT_CAPABILITY_GROUPS, FORMS_CAPABILITY_GROUP]
      : DEFAULT_CAPABILITY_GROUPS
  }, [isWorkspaceChat, formsEnabled])
  const defaultTools = useMemo(
    () => new Set(capabilityGroups.flatMap((group) => group.tools)),
    [capabilityGroups]
  )
  const index = useMemo(
    () =>
      buildChatToolIndex({
        registryActions,
        selectedTools,
        mcpIntegrations,
        selectedMcpIntegrations,
        mcpEnabled,
        defaultTools,
        formsEnabled,
        unconfiguredActions,
      }),
    [
      registryActions,
      selectedTools,
      mcpIntegrations,
      selectedMcpIntegrations,
      mcpEnabled,
      defaultTools,
      formsEnabled,
      unconfiguredActions,
    ]
  )
  const value = useMemo<ToolSelectionValue>(
    () => ({
      actions: selectedTools,
      mcpIntegrations: mcpEnabled ? selectedMcpIntegrations : [],
    }),
    [selectedTools, selectedMcpIntegrations, mcpEnabled]
  )
  const addedCount =
    selectedTools.length + (mcpEnabled ? selectedMcpIntegrations.length : 0)

  function handleChange(next: ToolSelectionValue) {
    if (next.actions !== value.actions) {
      onToolsChange(next.actions)
    }
    if (mcpEnabled && next.mcpIntegrations !== value.mcpIntegrations) {
      onMcpChange(next.mcpIntegrations)
    }
  }

  const footer = (
    <div className="flex min-w-0 items-center gap-3 text-muted-foreground">
      {capabilityGroups.length > 0 ? (
        <span className="hidden truncate lg:inline">
          {defaultsLabel(capabilityGroups)}
        </span>
      ) : null}
      {credentialsHref ? (
        <Link
          href={credentialsHref}
          className="flex shrink-0 items-center gap-1 rounded-sm hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
        >
          <KeyRoundIcon className="size-3.5" />
          Add credentials
        </Link>
      ) : null}
      {mcpEnabled && mcpIntegrationsHref ? (
        <Link
          href={mcpIntegrationsHref}
          className="flex shrink-0 items-center gap-1 rounded-sm hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
        >
          <PlugZapIcon className="size-3.5" />
          Connect MCP server
        </Link>
      ) : null}
    </div>
  )

  return (
    <>
      <PromptInputButton
        disabled={disabled}
        className="h-7 text-xs"
        aria-haspopup="dialog"
        onClick={() => setOpen(true)}
      >
        <SlidersHorizontalIcon className="size-4" />
        <span>{addedCount > 0 ? `Tools (${addedCount})` : "Tools"}</span>
      </PromptInputButton>
      <ToolPickerDialog
        index={index}
        open={open}
        onOpenChange={setOpen}
        value={value}
        onChange={handleChange}
        maxTools={MAX_SELECTABLE_TOOLS}
        maxMcpIntegrations={mcpEnabled ? MAX_SELECTABLE_TOOLS : null}
        disabled={disabled}
        approvalsEnabled={false}
        mcpEnabled={mcpEnabled}
        footer={footer}
      />
    </>
  )
}
