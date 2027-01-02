"use client"

import {
  ChevronRightIcon,
  CircleAlertIcon,
  CircleCheckIcon,
  CircleSlashIcon,
  CircleXIcon,
  type LucideIcon,
  MousePointerClickIcon,
  TerminalIcon,
} from "lucide-react"
import { type ReactNode, useId, useMemo, useState } from "react"
import type {
  HypothesisToolCallRead,
  ToolCallRead,
  ToolCallStance,
  ToolInputRead,
} from "@/client"
import {
  getCategoryTextClass,
  SEVERITIES,
  STATUSES,
} from "@/components/cases/case-categories"
import {
  isCaseTool,
  TriageCaseCallInput,
} from "@/components/cases/triage-case-call-input"
import {
  isKnowledgeSearch,
  TriageKnowledgeResults,
} from "@/components/cases/triage-knowledge-results"
import { TriageText } from "@/components/cases/triage-text"
import { CopyButton } from "@/components/copy-button"
import { getIcon, getMcpProviderIconId, ProviderIcon } from "@/components/icons"
import { JsonViewWithControls } from "@/components/json-viewer"
import { Skeleton } from "@/components/ui/skeleton"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { useCaseTriageToolCall } from "@/hooks/use-case-triage"
import { TOOL_CALL_STANCE_LABELS } from "@/lib/triage"
import {
  buildHighlightView,
  buildInputView,
  filledColumns,
  formatCallDuration,
  highlightedRowsNote,
  type ResultField,
  type ResultTable,
  truncatedResultNote,
} from "@/lib/triage-tool-calls"
import { cn } from "@/lib/utils"

const ICON_CLASS = "size-5 rounded-sm p-[3px]"

const TEXT_BUTTON_CLASS =
  "rounded-sm text-xs text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"

/** Harness tools that start a subagent, which get the icon of agents. */
const SUBAGENT_TOOLS: readonly string[] = ["Agent", "Task"]

const STANCE_ICONS: Record<ToolCallStance, LucideIcon> = {
  supports: CircleCheckIcon,
  refutes: CircleXIcon,
}

const STANCE_ICON_CLASS: Record<ToolCallStance, string> = {
  supports: getCategoryTextClass(STATUSES.resolved.color),
  refutes: "text-muted-foreground",
}

/** Props for {@link TriageToolCallCard}. */
export interface TriageToolCallCardProps {
  caseId: string
  workspaceId: string
  call: ToolCallRead
  /** How a hypothesis cites the call; absent for a call none of them cites. */
  citation?: HypothesisToolCallRead
  /** One dense row without highlights, for the calls no hypothesis cites. */
  compact?: boolean
}

/**
 * One tool call as an analyst reads it: the tool, why the agent says it
 * mattered, the stored query or input under its label, what came back, the
 * agent's reading of it, and the rows or fields that mattered. What came back
 * is written by the system and kept apart from the agent's words, so a failed
 * or empty call cannot read as a finding. Everything is laid out from the
 * shape of the stored values, so any tool works. The raw arguments and result
 * are only read when asked for.
 */
export function TriageToolCallCard({
  caseId,
  workspaceId,
  call,
  citation,
  compact = false,
}: TriageToolCallCardProps) {
  const [rawOpen, setRawOpen] = useState(false)
  const rawId = useId()
  const input = citation?.input ?? call.input
  // The API repeats the system's line when the agent wrote no summary.
  const reading =
    citation && citation.result_summary !== call.result_preview
      ? citation.result_summary
      : ""

  const inputView = isCaseTool(call) ? (
    <TriageCaseCallInput
      call={call}
      caseId={caseId}
      workspaceId={workspaceId}
    />
  ) : (
    input && <ToolInput input={input} />
  )

  const resultView = isKnowledgeSearch(call) ? (
    <TriageKnowledgeResults
      call={call}
      caseId={caseId}
      workspaceId={workspaceId}
    />
  ) : (
    <ToolResult call={call} />
  )

  const rawToggle = (
    <button
      type="button"
      aria-expanded={rawOpen}
      aria-controls={rawId}
      onClick={() => setRawOpen((open) => !open)}
      className={cn(TEXT_BUTTON_CLASS, "flex shrink-0 items-center gap-1")}
    >
      <ChevronRightIcon
        className={cn("size-3 transition-transform", rawOpen && "rotate-90")}
      />
      Raw call
    </button>
  )
  const meta = (
    <span className="ml-auto flex shrink-0 items-center gap-3 text-muted-foreground">
      {call.status === "running" ? <span>Running</span> : null}
      {call.duration_ms !== null ? (
        <span className="tabular-nums">
          {formatCallDuration(call.duration_ms)}
        </span>
      ) : null}
      {compact ? rawToggle : null}
    </span>
  )
  const raw = rawOpen ? (
    <RawToolCall
      id={rawId}
      caseId={caseId}
      workspaceId={workspaceId}
      call={call}
    />
  ) : null

  if (compact) {
    return (
      <div className="flex min-w-0 flex-col gap-1.5 text-xs">
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
          <ToolIdentity call={call} />
          {meta}
        </div>
        <div className="flex min-w-0 flex-col gap-1.5 pl-7">
          {inputView}
          {resultView}
          {raw}
        </div>
      </div>
    )
  }

  return (
    <div className="flex min-w-0 flex-col gap-3 rounded-md border p-3 text-xs">
      <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
        <ToolIdentity call={call} />
        {citation ? <StanceLabel stance={citation.stance} /> : null}
        {meta}
      </div>
      {citation?.question ? (
        <LabelledText label="Why it mattered">
          <TriageText text={citation.question} />
        </LabelledText>
      ) : null}
      {inputView}
      <div className="flex min-w-0 flex-col gap-1">
        <LabelledText label="Result">{resultView}</LabelledText>
        {reading ? (
          <LabelledText label="Agent's reading">
            <TriageText text={reading} />
          </LabelledText>
        ) : null}
      </div>
      <Highlights call={call} citation={citation} />
      <div className="flex text-muted-foreground">{rawToggle}</div>
      {raw}
    </div>
  )
}

/** A call shown only to say which subagent made the calls under it. */
export function TriageParentCall({
  call,
  note,
}: {
  call: ToolCallRead
  note: string
}) {
  return (
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-xs">
      <ToolIdentity call={call} />
      <span className="ml-auto text-muted-foreground">{note}</span>
    </div>
  )
}

function ToolIdentity({ call }: { call: ToolCallRead }) {
  const source =
    call.integration ?? (call.tool_kind === "builtin" ? "Built-in" : null)
  let icon: ReactNode
  if (call.tool_kind === "mcp_tool") {
    icon = (
      <ProviderIcon
        providerId={getMcpProviderIconId(call.integration)}
        className={ICON_CLASS}
      />
    )
  } else if (call.tool_kind === "builtin") {
    const Icon = SUBAGENT_TOOLS.includes(call.tool_name)
      ? MousePointerClickIcon
      : TerminalIcon
    icon = <Icon className={cn(ICON_CLASS, "bg-muted text-muted-foreground")} />
  } else {
    icon = getIcon(call.tool_name, { className: ICON_CLASS })
  }
  return (
    <>
      {icon}
      <span className="min-w-0 break-words font-medium">
        {call.display_name}
      </span>
      {source ? <span className="text-muted-foreground">{source}</span> : null}
      {call.subagent_type ? (
        <span className="text-muted-foreground">
          by {call.subagent_type} subagent
        </span>
      ) : null}
    </>
  )
}

function StanceLabel({ stance }: { stance: ToolCallStance }) {
  const Icon = STANCE_ICONS[stance]
  return (
    <span className="flex h-5 shrink-0 items-center gap-1 rounded-sm border px-1.5 text-[11px]">
      <Icon className={cn("size-3", STANCE_ICON_CLASS[stance])} />
      {TOOL_CALL_STANCE_LABELS[stance]}
    </span>
  )
}

function LabelledText({
  label,
  children,
}: {
  label: string
  children: ReactNode
}) {
  return (
    <div className="grid min-w-0 grid-cols-[96px_minmax(0,1fr)] gap-x-2 leading-5">
      <span className="text-muted-foreground">{label}</span>
      <div className="min-w-0 break-words">{children}</div>
    </div>
  )
}

/** What the call returned, in the system's words rather than the agent's. */
function ToolResult({ call }: { call: ToolCallRead }) {
  if (call.status === "running") {
    return <p className="text-muted-foreground">Waiting for the result</p>
  }
  if (call.status === "failed") {
    return (
      <p className="flex min-w-0 items-start gap-1.5 font-mono text-[11px] font-medium leading-5">
        <CircleAlertIcon
          className={cn(
            "mt-1 size-3 shrink-0",
            getCategoryTextClass(SEVERITIES.high.color)
          )}
        />
        <span className="line-clamp-4 min-w-0 whitespace-pre-line break-words">
          Failed: {call.result_preview || call.error || "no error message"}
        </span>
      </p>
    )
  }
  if (call.result_kind === "empty") {
    return (
      <p className="flex items-center gap-1.5 font-mono text-[11px] font-medium leading-5">
        <CircleSlashIcon className="size-3 shrink-0" />
        {call.result_preview ?? "No results"}
      </p>
    )
  }
  return (
    <p className="line-clamp-2 break-words font-mono text-[11px] leading-5 text-muted-foreground">
      {call.result_preview ?? "No results"}
    </p>
  )
}

/**
 * The stored query or input under its label. A short value is a one-line
 * pill; a query keeps its line breaks and collapses when it is long.
 */
function ToolInput({ input }: { input: ToolInputRead }) {
  const [expanded, setExpanded] = useState(false)
  const contentId = useId()
  const view = useMemo(() => buildInputView(input), [input])
  const copyButton = (
    <CopyButton
      value={view.text}
      toastMessage={`Copied ${input.label}`}
      tooltipMessage={`Copy ${input.label}`}
      className="shrink-0"
    />
  )
  const truncatedNote = input.truncated ? (
    <span className="shrink-0 text-[11px] text-muted-foreground">
      Cut to the stored size
    </span>
  ) : null

  if (view.inline) {
    return (
      <div className="flex w-fit max-w-full items-center gap-2 overflow-hidden rounded-md border bg-muted/40 py-1 pl-2 pr-1.5">
        <span className="shrink-0 text-[11px] text-muted-foreground">
          {input.label}
        </span>
        <code className="min-w-0 break-all font-mono text-[11px]">
          {view.text}
        </code>
        {truncatedNote}
        {copyButton}
      </div>
    )
  }
  return (
    <div className="min-w-0 overflow-hidden rounded-md border bg-muted/40">
      <div className="flex items-center gap-2 py-1 pl-2 pr-1.5">
        <span className="text-[11px] text-muted-foreground">{input.label}</span>
        <span className="ml-auto flex items-center gap-2">
          {truncatedNote}
          {view.collapsible ? (
            <button
              type="button"
              aria-expanded={expanded}
              aria-controls={contentId}
              onClick={() => setExpanded((open) => !open)}
              className={TEXT_BUTTON_CLASS}
            >
              {expanded ? "Collapse" : "Expand"}
            </button>
          ) : null}
          {copyButton}
        </span>
      </div>
      <pre
        id={contentId}
        className={cn(
          "whitespace-pre-wrap break-words px-2 pb-2 font-mono text-[11px] leading-[18px]",
          view.collapsible &&
            !expanded &&
            "max-h-[116px] overflow-hidden [mask-image:linear-gradient(to_bottom,black_60%,transparent)]",
          expanded && "max-h-[480px] overflow-auto"
        )}
      >
        {view.text}
      </pre>
    </div>
  )
}

function Highlights({
  call,
  citation,
}: {
  call: ToolCallRead
  citation?: HypothesisToolCallRead
}) {
  const view = useMemo(
    () => buildHighlightView(citation?.highlights ?? [], call.result_columns),
    [citation?.highlights, call.result_columns]
  )
  const note = highlightedRowsNote(call, view)
  return (
    <>
      {view.tables.map((table) => (
        <HighlightTable key={table.path} table={table} />
      ))}
      {view.fields.length > 0 ? <HighlightFields fields={view.fields} /> : null}
      {note ? (
        <p className="text-[11px] tabular-nums text-muted-foreground">{note}</p>
      ) : null}
    </>
  )
}

function HighlightTable({ table }: { table: ResultTable }) {
  const columns = filledColumns(table)
  return (
    <div className="min-w-0 overflow-x-auto rounded-md border">
      <Table className="text-[11px]">
        <TableHeader>
          <TableRow className="hover:bg-transparent">
            {columns.map((column) => (
              <TableHead
                key={column}
                className="h-7 whitespace-nowrap px-2 text-[11px] font-normal text-muted-foreground"
              >
                {column}
              </TableHead>
            ))}
          </TableRow>
        </TableHeader>
        <TableBody>
          {table.rows.map((row) => (
            <TableRow key={row.key} className="hover:bg-transparent">
              {columns.map((column) => {
                const value = row.cells[column]
                return (
                  <TableCell
                    key={column}
                    title={value}
                    className="max-w-[280px] truncate px-2 py-1.5 font-mono"
                  >
                    {value}
                  </TableCell>
                )
              })}
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  )
}

function HighlightFields({ fields }: { fields: ResultField[] }) {
  return (
    <dl className="grid min-w-0 grid-cols-[minmax(0,max-content)_minmax(0,1fr)] gap-x-4 gap-y-1 text-[11px]">
      {fields.map((field) => (
        <div key={field.path} className="contents">
          <dt
            title={field.path}
            className="max-w-[220px] truncate text-muted-foreground"
          >
            {field.label}
          </dt>
          <dd className="line-clamp-4 whitespace-pre-wrap break-words font-mono">
            {field.value}
          </dd>
        </div>
      ))}
    </dl>
  )
}

/** The stored arguments and result of a call, as they were recorded. */
function RawToolCall({
  id,
  caseId,
  workspaceId,
  call,
}: {
  id: string
  caseId: string
  workspaceId: string
  call: ToolCallRead
}) {
  const { toolCall, toolCallIsLoading, toolCallError } = useCaseTriageToolCall({
    workspaceId,
    caseId,
    toolCallId: call.id,
    enabled: true,
  })
  let content: ReactNode = null
  if (toolCallIsLoading) {
    content = <Skeleton className="h-16 w-full" />
  } else if (toolCallError || !toolCall) {
    content = (
      <p role="alert" className="text-muted-foreground">
        The raw call could not be loaded.
      </p>
    )
  } else {
    content = (
      <>
        <RawValue
          title="Arguments"
          value={toolCall.arguments}
          note={
            toolCall.arguments_truncated
              ? "Long values are cut to the stored size"
              : null
          }
        />
        {toolCall.status === "failed" ? (
          <RawValue title="Error" value={toolCall.error} note={null} />
        ) : (
          <RawValue
            title="Result"
            value={toolCall.result}
            note={truncatedResultNote(toolCall, toolCall.result)}
          />
        )}
      </>
    )
  }
  return (
    <section
      id={id}
      aria-label={`Raw call ${call.ref}`}
      className="flex min-w-0 flex-col gap-3"
    >
      <p className="break-all font-mono text-[11px] text-muted-foreground">
        {call.ref} {call.tool_name}
      </p>
      {content}
    </section>
  )
}

function RawValue({
  title,
  value,
  note,
}: {
  title: string
  value: unknown
  note: string | null
}) {
  const structured = typeof value === "object" && value !== null
  const text =
    typeof value === "string" ? value : JSON.stringify(value, null, 2)
  let body: ReactNode
  if (structured) {
    body = (
      <JsonViewWithControls
        src={value}
        defaultExpanded
        className="max-h-80 overflow-auto"
      />
    )
  } else if (value === null || value === undefined || value === "") {
    body = <p className="text-muted-foreground">Nothing was stored.</p>
  } else {
    body = (
      <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-md border bg-muted/40 p-2 font-mono text-[11px]">
        {text}
      </pre>
    )
  }
  return (
    <div className="flex min-w-0 flex-col gap-1.5">
      <div className="flex items-center gap-2">
        <span className="font-medium">{title}</span>
        {note ? <span className="text-muted-foreground">{note}</span> : null}
        {text ? (
          <CopyButton
            value={text}
            toastMessage={`Copied ${title.toLowerCase()}`}
            tooltipMessage={`Copy ${title.toLowerCase()}`}
            className="ml-auto"
          />
        ) : null}
      </div>
      {body}
    </div>
  )
}
