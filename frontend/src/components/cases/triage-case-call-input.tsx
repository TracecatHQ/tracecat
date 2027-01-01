"use client"

import Link from "next/link"
import type { ToolCallRead } from "@/client"
import {
  useCaseTriageToolCall,
  useTriageTargetCase,
} from "@/hooks/use-case-triage"
import { formatResultValue } from "@/lib/triage-tool-calls"

const UUID_PATTERN = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i
const CASE_TOOL_PATTERN = /^(core\.cases|resource\.case)\./

/** How many cases of one call are named before the rest are counted. */
const MAX_NAMED_CASES = 10

/** Whether a tool acts on cases, so its card names the case. */
export function isCaseTool(call: ToolCallRead): boolean {
  return CASE_TOOL_PATTERN.test(call.tool_name)
}

function toIds(value: unknown): string[] {
  const values = Array.isArray(value) ? value : [value]
  return values.filter(
    (id): id is string => typeof id === "string" && id !== ""
  )
}

/**
 * What a case tool was asked to do: the case it targets, its sub-cases and the
 * values it set. The list of calls carries one argument per call, so the
 * target is read from the stored arguments.
 */
export function TriageCaseCallInput({
  call,
  caseId,
  workspaceId,
}: {
  call: ToolCallRead
  /** The case being viewed. */
  caseId: string
  workspaceId: string
}) {
  const { toolCall, toolCallIsLoading } = useCaseTriageToolCall({
    workspaceId,
    caseId,
    toolCallId: call.id,
    enabled: true,
  })
  if (!toolCall) {
    return (
      <p className="text-muted-foreground">
        {toolCallIsLoading
          ? "Loading the target case"
          : "The target case could not be loaded."}
      </p>
    )
  }
  const { case_id, parent_case_id, case_ids, ...rest } = toolCall.arguments
  const changes = Object.entries(rest).filter(
    ([, value]) => value !== null && value !== ""
  )
  const targets: [string, string[]][] = [
    ["Case", toIds(case_id)],
    ["Parent case", toIds(parent_case_id)],
    ["Sub-cases", toIds(case_ids)],
  ]
  return (
    <dl className="grid min-w-0 grid-cols-[96px_minmax(0,1fr)] gap-x-2 gap-y-1 leading-5">
      {targets.map(([label, ids]) =>
        ids.length > 0 ? (
          <div key={label} className="contents">
            <dt className="text-muted-foreground">{label}</dt>
            <dd className="flex min-w-0 flex-col">
              {ids.slice(0, MAX_NAMED_CASES).map((id) => (
                <CaseName
                  key={id}
                  id={id}
                  caseId={caseId}
                  workspaceId={workspaceId}
                />
              ))}
              {ids.length > MAX_NAMED_CASES ? (
                <span className="text-muted-foreground">
                  and {ids.length - MAX_NAMED_CASES} more
                </span>
              ) : null}
            </dd>
          </div>
        ) : null
      )}
      {changes.map(([name, value]) => (
        <div key={name} className="contents">
          <dt className="truncate text-muted-foreground" title={name}>
            {name.charAt(0).toUpperCase() + name.slice(1).replaceAll("_", " ")}
          </dt>
          <dd className="line-clamp-4 whitespace-pre-wrap break-words">
            {formatResultValue(value)}
          </dd>
        </div>
      ))}
    </dl>
  )
}

function CaseName({
  id,
  caseId,
  workspaceId,
}: {
  id: string
  caseId: string
  workspaceId: string
}) {
  const isCurrent = id.toLowerCase() === caseId.toLowerCase()
  const isUuid = UUID_PATTERN.test(id)
  const { targetCase } = useTriageTargetCase({
    workspaceId,
    caseId: id,
    enabled: isUuid,
  })
  const name = targetCase ? (
    <>
      <span className="font-mono text-[11px]">{targetCase.short_id}</span>{" "}
      {isCurrent ? "(this case)" : targetCase.summary}
    </>
  ) : (
    <span className="break-all font-mono text-[11px]">{id}</span>
  )
  if (isCurrent || !targetCase) {
    return <span className="min-w-0 break-words">{name}</span>
  }
  return (
    <Link
      href={`/workspaces/${workspaceId}/cases/${id}`}
      className="min-w-0 break-words underline-offset-2 hover:underline"
    >
      {name}
    </Link>
  )
}
