"use client"

import { CopyIcon } from "lucide-react"
import type { ReactNode } from "react"
import type { ToolVerbs } from "@/components/ai-elements/tool"
import { getIcon } from "@/components/icons"
import { Button } from "@/components/ui/button"
import type { ResourceToolLabel } from "@/lib/chat"
import { copyToClipboard } from "@/lib/utils"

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

/** `resource.<kind>.<slug>_<8 hex of the resource ID>.<operation>` */
const RESOURCE_TOOL_NAME =
  /^resource\.([a-z]+)\.([a-z0-9_]+)_[0-9a-f]{8}\.([a-z_]+)$/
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

/** The resource label in a tool part's `tracecat` call metadata, if any. */
export function getResourceToolLabel(
  metadata: unknown
): ResourceToolLabel | undefined {
  const resource = asRecord(asRecord(metadata)?.tracecat)?.resource
  const label = asRecord(resource)
  if (
    typeof label?.kind === "string" &&
    typeof label.operation === "string" &&
    typeof label.display_name === "string"
  ) {
    return label as ResourceToolLabel
  }
  return undefined
}

/**
 * How a generated resource tool reads, or null for any other tool. Names the
 * resource by its backend label, else by the slug in the tool name.
 */
export function getResourceToolDisplay(
  toolName: string,
  input: unknown,
  label: ResourceToolLabel | undefined,
  iconProps?: { className?: string }
): ResourceToolDisplay | null {
  const match = RESOURCE_TOOL_NAME.exec(toolName)
  if (!match) {
    return null
  }
  const [, kind, slug, operationName] = match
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
    label?.kind === kind && label.operation === operationName
      ? (getNonEmptyString(label.display_name) ?? getNameFromSlug(kind, slug))
      : getNameFromSlug(kind, slug)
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
