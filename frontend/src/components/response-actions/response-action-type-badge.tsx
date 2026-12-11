import {
  LayoutTemplateIcon,
  type LucideIcon,
  MousePointerClickIcon,
  SquareFunctionIcon,
  WorkflowIcon,
  ZapIcon,
} from "lucide-react"
import type { ResponseActionRead } from "@/client"
import { Badge } from "@/components/ui/badge"
import { cn } from "@/lib/utils"

interface ResponseActionTypeDisplay {
  label: string
  icon: LucideIcon
}

const WORKFLOW_TYPE: ResponseActionTypeDisplay = {
  label: "Workflow",
  icon: WorkflowIcon,
}

const AGENT_TYPE: ResponseActionTypeDisplay = {
  label: "Agent",
  icon: MousePointerClickIcon,
}

// Same icons as the type filter on the actions page.
const ACTION_TYPES: Record<string, ResponseActionTypeDisplay> = {
  udf: { label: "Python UDF", icon: SquareFunctionIcon },
  template: { label: "YAML template", icon: LayoutTemplateIcon },
}

const UNKNOWN_ACTION_TYPE: ResponseActionTypeDisplay = {
  label: "Action",
  icon: ZapIcon,
}

/** Badge naming what a response action runs: a workflow, an agent, a Python UDF, or a YAML template. */
export function ResponseActionTypeBadge({
  responseAction,
  className,
}: {
  responseAction: Pick<ResponseActionRead, "kind" | "action_type">
  className?: string
}) {
  let display = WORKFLOW_TYPE
  if (responseAction.kind === "agent") {
    display = AGENT_TYPE
  } else if (responseAction.kind !== "workflow") {
    display =
      ACTION_TYPES[responseAction.action_type ?? ""] ?? UNKNOWN_ACTION_TYPE
  }
  const Icon = display.icon
  return (
    <Badge
      variant="secondary"
      className={cn(
        "h-5 shrink-0 gap-1 px-2 text-[10px] font-normal",
        className
      )}
    >
      <Icon className="size-3 shrink-0" />
      {display.label}
    </Badge>
  )
}
