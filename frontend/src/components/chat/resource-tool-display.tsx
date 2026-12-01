"use client"

import { CopyIcon } from "lucide-react"
import { createContext, type ReactNode, useContext } from "react"
import type { AgentPresetRead } from "@/client"
import type { ToolVerbs } from "@/components/ai-elements/tool"
import { getIcon } from "@/components/icons"
import { Button } from "@/components/ui/button"
import { parseResourceToolName } from "@/lib/resource-tool-names"
import { copyToClipboard } from "@/lib/utils"

/** Resource name by generated tool name, read from the chat's preset. */
export type ResourceToolNames = ReadonlyMap<string, string>

const EMPTY_RESOURCE_TOOL_NAMES: ResourceToolNames = new Map()

/**
 * Names the chat's bound resources. Surfaces without a preset leave it empty
 * and fall back to the slug in the tool name.
 */
export const ResourceToolNamesContext = createContext<ResourceToolNames>(
  EMPTY_RESOURCE_TOOL_NAMES
)

/** Resource names for tool lines in the current chat. */
export function useResourceToolNames(): ResourceToolNames {
  return useContext(ResourceToolNamesContext)
}

/** Maps each tool a preset's resources generate to its resource's name. */
export function getResourceToolNames(
  preset:
    | Pick<AgentPresetRead, "resource_bindings" | "skill_resource_bindings">
    | null
    | undefined
): ResourceToolNames {
  const names = new Map<string, string>()
  for (const binding of [
    ...(preset?.resource_bindings ?? []),
    ...(preset?.skill_resource_bindings ?? []),
  ]) {
    for (const tool of binding.tools) {
      if (binding.name) names.set(tool.name, binding.name)
    }
  }
  return names
}

/** How a resource tool call reads in the chat. */
export type ResourceToolDisplay = {
  /** The resource's name and any input detail, e.g. `alerts_q4 for “ssh”`. */
  title: string
  icon: ReactNode
  verbs: ToolVerbs
  /** The call as an instruction, e.g. `Search alerts_q4`, for approval cards. */
  label: string
}

type ResourceOperation = {
  running: string
  done: string
  /** The instruction form; the failed and approval verbs derive from it. */
  action: string
  /** Text after the resource name, read from the call's input. */
  detail?: (input: Record<string, unknown>) => string | null
}

const CASE_SLUG = /^case_(\d+)$/

const RESOURCE_KIND_ICONS: Record<string, string> = {
  table: "core.table",
  case: "core.cases",
}

const RESOURCE_OPERATIONS: Record<string, Record<string, ResourceOperation>> = {
  table: {
    search_rows: {
      running: "Searching",
      done: "Searched",
      action: "Search",
      detail: (input) => {
        const term = getNonEmptyString(input.search_term)
        return term ? ` for “${term}”` : null
      },
    },
    lookup_rows: {
      running: "Looking up",
      done: "Looked up",
      action: "Look up",
      detail: (input) => {
        const column = getNonEmptyString(input.column)
        return column && "value" in input
          ? ` where ${column} = ${formatValue(input.value)}`
          : null
      },
    },
    insert_row: {
      running: "Adding a row to",
      done: "Added a row to",
      action: "Add a row to",
    },
    update_row: {
      running: "Updating a row in",
      done: "Updated a row in",
      action: "Update a row in",
    },
  },
  case: {
    get: { running: "Reading", done: "Read", action: "Read" },
    list_comments: {
      running: "Reading comments on",
      done: "Read comments on",
      action: "Read comments on",
    },
    update: {
      running: "Updating",
      done: "Updated",
      action: "Update",
      detail: (input) => {
        const fields = Object.entries(input)
          .filter(([key, value]) => key !== "append" && value != null)
          .map(([key]) => key)
        return fields.length > 0 ? `: ${fields.join(", ")}` : null
      },
    },
    add_comment: {
      running: "Commenting on",
      done: "Commented on",
      action: "Comment on",
    },
  },
}

/**
 * How a generated resource tool reads, or null for any other tool. Names the
 * resource from `names`, else by the slug in the tool name.
 */
export function getResourceToolDisplay(
  toolName: string,
  input: unknown,
  names: ResourceToolNames,
  iconProps?: { className?: string }
): ResourceToolDisplay | null {
  const parts = parseResourceToolName(toolName)
  if (!parts) {
    return null
  }
  const { kind, slug, operation: operationName } = parts
  const operations = Object.hasOwn(RESOURCE_OPERATIONS, kind)
    ? RESOURCE_OPERATIONS[kind]
    : undefined
  const operation =
    operations && Object.hasOwn(operations, operationName)
      ? operations[operationName]
      : undefined
  if (!operation) {
    return null
  }
  const name =
    getNonEmptyString(names.get(toolName)) ?? getNameFromSlug(kind, slug)
  const record = asRecord(parseInput(input))
  const title = `${name}${(record && operation.detail?.(record)) ?? ""}`
  const action = lowerFirst(operation.action)
  return {
    title,
    icon: getIcon(RESOURCE_KIND_ICONS[kind], iconProps),
    verbs: {
      running: operation.running,
      done: operation.done,
      failed: `Failed to ${action}`,
      approval: `Waiting for approval to ${action}`,
    },
    label: `${operation.action} ${title}`,
  }
}

/** The generated tool's raw name, kept visible to debug calls and approvals. */
export function ResourceToolName({ toolName }: { toolName: string }) {
  return (
    <div className="flex min-w-0 items-center gap-1 text-[11px] text-muted-foreground">
      <span className="truncate font-mono">{toolName}</span>
      <Button
        type="button"
        size="icon"
        variant="ghost"
        aria-label="Copy tool name"
        onClick={() =>
          copyToClipboard({ value: toolName, message: "Copied tool name" })
        }
        className="size-5 shrink-0 text-muted-foreground/60 hover:text-foreground [&_svg]:size-3"
      >
        <CopyIcon />
      </Button>
    </div>
  )
}

function getNameFromSlug(kind: string, slug: string): string {
  const caseNumber = kind === "case" ? CASE_SLUG.exec(slug)?.[1] : undefined
  return caseNumber ? `CASE-${caseNumber}` : slug
}

function formatValue(value: unknown): string {
  if (typeof value === "string") {
    return value
  }
  return JSON.stringify(value) ?? String(value)
}

function lowerFirst(text: string): string {
  return text.charAt(0).toLowerCase() + text.slice(1)
}

function getNonEmptyString(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value.trim() : null
}

function parseInput(input: unknown): unknown {
  if (typeof input !== "string") {
    return input
  }
  try {
    return JSON.parse(input)
  } catch {
    return null
  }
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null
}
