"use client"

import {
  Tool,
  ToolContent,
  ToolHeader,
  ToolInput,
  type ToolState,
} from "@/components/ai-elements/tool"
import {
  getResourceToolDisplay,
  ResourceToolName,
  type ResourceToolNames,
} from "@/components/chat/resource-tool-display"
import { getIcon } from "@/components/icons"
import type { ApprovalCard } from "@/lib/chat"
import { cn, reconstructActionType } from "@/lib/utils"

const TOOL_ICON_PROPS = { className: "size-5 p-[3px]" } as const

/** An approval's tool as the card names it. */
export type ApprovalTool = ReturnType<typeof getApprovalTool>

/** How an approval names its tool; resource tools read as their call. */
export function getApprovalTool(
  approval: ApprovalCard,
  names: ResourceToolNames
) {
  const actionId = reconstructActionType(approval.tool_name)
  const resource = getResourceToolDisplay(
    actionId,
    approval.args,
    names,
    TOOL_ICON_PROPS
  )
  return {
    actionId,
    resource,
    icon: resource?.icon ?? getIcon(actionId, TOOL_ICON_PROPS),
    name: resource?.label ?? actionId,
  }
}

/** The tool's icon and name in an approval header or row. */
export function ApprovalToolName({
  tool,
  className,
}: {
  tool: ApprovalTool
  className: string
}) {
  return (
    <>
      {tool.icon}
      <span
        title={tool.actionId}
        className={cn(className, !tool.resource && "font-mono")}
      >
        {tool.name}
      </span>
    </>
  )
}

/** A decided or waiting call, drawn as a tool line. */
export function ApprovalToolLine({
  tool,
  args,
  state,
}: {
  tool: ApprovalTool
  args: unknown
  state: ToolState
}) {
  return (
    <Tool>
      <ToolHeader
        title={tool.resource?.title ?? tool.actionId}
        verbs={tool.resource?.verbs}
        state={state}
        icon={tool.icon}
      />
      <ToolContent>
        {tool.resource ? <ResourceToolName toolName={tool.actionId} /> : null}
        <ToolInput input={args} />
      </ToolContent>
    </Tool>
  )
}

/** The tool line state for a call waiting in the composer. */
export function getWaitingToolState(sent: boolean, denied: boolean): ToolState {
  if (denied) {
    return "output-denied"
  }
  return sent ? "input-available" : "approval-requested"
}
