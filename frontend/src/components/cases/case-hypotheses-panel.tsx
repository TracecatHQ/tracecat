"use client"

import {
  ChevronRightIcon,
  CircleCheckIcon,
  CircleDotIcon,
  CircleHelpIcon,
  CircleXIcon,
  ConeIcon,
  LibraryIcon,
  type LucideIcon,
  PlusIcon,
  UserIcon,
} from "lucide-react"
import Link from "next/link"
import { type ReactNode, useState } from "react"
import type {
  CaseVerdict,
  HypothesisRead,
  HypothesisStatus,
  ToolCallRead,
} from "@/client"
import { AddHypothesisDialog } from "@/components/cases/add-hypothesis-dialog"
import {
  getCategoryTextClass,
  STATUSES,
} from "@/components/cases/case-categories"
import { CaseTriageHeader } from "@/components/cases/case-triage-header"
import { TriageText } from "@/components/cases/triage-text"
import {
  TriageParentCall,
  TriageToolCallCard,
} from "@/components/cases/triage-tool-call-card"
import { ListEmptyState } from "@/components/list-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible"
import { useCaseTriage } from "@/hooks/use-case-triage"
import {
  HYPOTHESIS_KIND_LABELS,
  HYPOTHESIS_STATUS_LABELS,
  isTriageActive,
  MITRE_TACTIC_LABELS,
} from "@/lib/triage"
import { buildCallTree, type CallNode } from "@/lib/triage-call-tree"
import { cn } from "@/lib/utils"

const STATUS_ICONS: Record<HypothesisStatus, LucideIcon> = {
  open: CircleDotIcon,
  supported: CircleCheckIcon,
  refuted: CircleXIcon,
  inconclusive: CircleHelpIcon,
}

// The case status colors: resolved for supported, on hold for inconclusive.
const STATUS_ICON_CLASS: Record<HypothesisStatus, string> = {
  open: "text-primary",
  supported: getCategoryTextClass(STATUSES.resolved.color),
  refuted: "text-muted-foreground",
  inconclusive: getCategoryTextClass(STATUSES.on_hold.color),
}

const BADGE_CLASS = "h-5 px-1.5 text-[11px] font-normal text-muted-foreground"

const TRIGGER_CLASS =
  "group/trigger flex w-full min-w-0 items-start gap-2 rounded-sm text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"

const CHEVRON_CLASS =
  "size-3.5 shrink-0 text-muted-foreground transition-transform group-data-[state=open]/trigger:rotate-90"

/** Props for {@link CaseHypothesesPanel}. */
export interface CaseHypothesesPanelProps {
  caseId: string
  workspaceId: string
  /** The case's current verdict. */
  verdict: CaseVerdict | null | undefined
  onVerdictChange: (verdict: CaseVerdict | null) => Promise<unknown>
}

/**
 * The Hypotheses tab of a case: the triage result, then one block per
 * hypothesis with the tool calls the agent cited for or against it, and the
 * run's other tool calls at the end. Analysts can add a hypothesis, which
 * re-runs triage.
 */
export function CaseHypothesesPanel({
  caseId,
  workspaceId,
  verdict,
  onVerdictChange,
}: CaseHypothesesPanelProps) {
  const [dialogOpen, setDialogOpen] = useState(false)
  const { caseTriage, caseTriageIsLoading, caseTriageError } = useCaseTriage({
    workspaceId,
    caseId,
  })

  if (caseTriageIsLoading) {
    return <CenteredSpinner />
  }
  if (caseTriageError) {
    return (
      <AlertNotification
        level="error"
        message={`Error loading hypotheses: ${caseTriageError.message}`}
      />
    )
  }

  const addButton = (
    <Button
      variant="outline"
      size="sm"
      className="h-7"
      onClick={() => setDialogOpen(true)}
    >
      <PlusIcon className="mr-1 size-3.5" />
      Add hypothesis
    </Button>
  )
  const dialog = (
    <AddHypothesisDialog
      open={dialogOpen}
      onOpenChange={setDialogOpen}
      caseId={caseId}
      workspaceId={workspaceId}
    />
  )
  if (!caseTriage) {
    return (
      <>
        <ListEmptyState
          icon={ConeIcon}
          title="No hypotheses yet"
          description="This case has not been triaged."
        >
          {addButton}
        </ListEmptyState>
        {dialog}
      </>
    )
  }
  const hypotheses = caseTriage.hypotheses ?? []
  const otherCalls = (caseTriage.tool_calls ?? []).filter((call) => !call.cited)
  const active = isTriageActive(caseTriage.status)
  return (
    <div className="flex min-w-0 max-w-5xl flex-col">
      <CaseTriageHeader
        workspaceId={workspaceId}
        caseTriage={caseTriage}
        verdict={verdict}
        onVerdictChange={onVerdictChange}
        actions={addButton}
      />
      {hypotheses.length > 0 ? (
        <ul aria-label="Hypotheses" className="flex flex-col divide-y">
          {hypotheses.map((hypothesis, index) => (
            <li key={hypothesis.id} className="py-5">
              <HypothesisBlock
                caseId={caseId}
                workspaceId={workspaceId}
                hypothesis={hypothesis}
                runCalls={caseTriage.tool_calls ?? []}
                defaultOpen={index === 0}
                active={active}
              />
            </li>
          ))}
        </ul>
      ) : (
        <p className="py-5 text-xs text-muted-foreground">
          {active
            ? "Hypotheses appear here when the agent gives its answer."
            : "The triage agent gave no hypothesis for this case."}
        </p>
      )}
      {otherCalls.length > 0 ? (
        <OtherCalls
          caseId={caseId}
          workspaceId={workspaceId}
          calls={otherCalls}
          runCalls={caseTriage.tool_calls ?? []}
          title={
            caseTriage.answer_stale ? "Calls of the failed run" : "Other calls"
          }
          citable={
            // The count is about the answer's run; the calls are the latest's.
            caseTriage.agent_session_id === caseTriage.answer_session_id
              ? (caseTriage.uncited_citable_calls ?? 0)
              : 0
          }
        />
      ) : null}
      {dialog}
    </div>
  )
}

function countLabel(count: number, noun: string): string {
  return `${count} ${noun}${count === 1 ? "" : "s"}`
}

/** How many cited calls speak for and against a hypothesis, in words. */
function citationLabel(hypothesis: HypothesisRead): string {
  const citations = hypothesis.tool_calls ?? []
  const refutes = citations.filter(
    (citation) => citation.stance === "refutes"
  ).length
  const supports = citations.length - refutes
  const parts: string[] = []
  if (supports > 0) {
    parts.push(`${supports} supporting`)
  }
  if (refutes > 0) {
    parts.push(`${refutes} refuting`)
  }
  return parts.length > 0 ? parts.join(", ") : "No calls"
}

/** What an analyst hypothesis says while the agent has not answered it. */
function unansweredText(hypothesis: HypothesisRead, active: boolean): string {
  if (hypothesis.explanation || hypothesis.status !== "open") {
    return ""
  }
  return active
    ? "The agent is checking this hypothesis."
    : "The agent has not answered this hypothesis."
}

function HypothesisBlock({
  caseId,
  workspaceId,
  hypothesis,
  runCalls,
  defaultOpen,
  active,
}: {
  caseId: string
  workspaceId: string
  hypothesis: HypothesisRead
  /** Every call of the latest run, to find what started a subagent's call. */
  runCalls: ToolCallRead[]
  defaultOpen: boolean
  /** Whether a triage run is queued or working. */
  active: boolean
}) {
  const citations = hypothesis.tool_calls ?? []
  const StatusIcon = STATUS_ICONS[hypothesis.status]
  const explanation =
    hypothesis.explanation || unansweredText(hypothesis, active)
  return (
    <Collapsible
      defaultOpen={defaultOpen}
      role="region"
      aria-label={hypothesis.title}
    >
      <CollapsibleTrigger className={TRIGGER_CLASS}>
        <ChevronRightIcon className={cn(CHEVRON_CLASS, "mt-[3px]")} />
        <StatusIcon
          aria-hidden
          className={cn(
            "mt-[3px] size-3.5 shrink-0",
            STATUS_ICON_CLASS[hypothesis.status]
          )}
        />
        <span className="min-w-0 flex-1 break-words text-sm font-medium">
          <TriageText text={hypothesis.title} />
        </span>
        <span className="shrink-0 pt-0.5 text-xs tabular-nums text-muted-foreground">
          {citationLabel(hypothesis)}
        </span>
      </CollapsibleTrigger>
      <div className="flex min-w-0 flex-col gap-2 pl-11 pt-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge variant="outline" className={BADGE_CLASS}>
            {HYPOTHESIS_STATUS_LABELS[hypothesis.status]}
          </Badge>
          <Badge variant="outline" className={BADGE_CLASS}>
            {HYPOTHESIS_KIND_LABELS[hypothesis.kind]}
          </Badge>
          {hypothesis.mitre_tactic ? (
            <Badge variant="outline" className={BADGE_CLASS}>
              {MITRE_TACTIC_LABELS[hypothesis.mitre_tactic]}
            </Badge>
          ) : null}
          {hypothesis.mitre_technique ? (
            <Badge variant="outline" className={cn(BADGE_CLASS, "font-mono")}>
              {hypothesis.mitre_technique}
            </Badge>
          ) : null}
          {hypothesis.knowledge_entry_id ? (
            <Link
              href={`/workspaces/${workspaceId}/cases/knowledge?entry=${encodeURIComponent(hypothesis.knowledge_entry_id)}`}
              className="inline-flex min-w-0 max-w-full items-center gap-1 rounded-sm text-xs text-muted-foreground underline-offset-2 hover:text-foreground hover:underline focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
            >
              <LibraryIcon aria-hidden className="size-3 shrink-0" />
              <span className="truncate">
                Knowledge:{" "}
                {hypothesis.knowledge_entry_title ?? "Knowledge entry"}
              </span>
            </Link>
          ) : null}
          {hypothesis.source === "analyst" ? (
            <Badge variant="outline" className={BADGE_CLASS}>
              <UserIcon className="mr-1 size-3" />
              Added by an analyst
            </Badge>
          ) : null}
        </div>
        {hypothesis.source === "analyst" && hypothesis.statement ? (
          <p className="max-w-prose whitespace-pre-wrap break-words text-xs leading-5 text-muted-foreground">
            {hypothesis.statement}
          </p>
        ) : null}
        {explanation ? (
          <p className="max-w-prose break-words text-xs leading-5">
            <TriageText text={explanation} />
          </p>
        ) : null}
      </div>
      <CollapsibleContent>
        {citations.length > 0 ? (
          <ul className="flex flex-col gap-3 pl-11 pt-3">
            <CallBranches
              nodes={buildCallTree(
                citations,
                (citation) => citation.tool_call,
                runCalls
              )}
              parentNote="Not cited here"
              nestedClassName="mt-3 flex flex-col gap-3 pl-6"
              renderCall={(citation) => (
                <TriageToolCallCard
                  caseId={caseId}
                  workspaceId={workspaceId}
                  call={citation.tool_call}
                  citation={citation}
                />
              )}
            />
          </ul>
        ) : (
          <p className="pl-11 pt-3 text-xs text-muted-foreground">
            No tool call is cited for this hypothesis.
          </p>
        )}
      </CollapsibleContent>
    </Collapsible>
  )
}

/** Calls in order, with those a subagent made indented under its start. */
function CallBranches<T>({
  nodes,
  renderCall,
  parentNote,
  className,
  nestedClassName,
}: {
  nodes: CallNode<T>[]
  renderCall: (item: T) => ReactNode
  /** Said on a parent that is only shown for context. */
  parentNote: string
  className?: string
  nestedClassName: string
}) {
  return nodes.map(({ call, item, children }) => (
    <li key={call.id} className={className}>
      {item === undefined ? (
        <TriageParentCall call={call} note={parentNote} />
      ) : (
        renderCall(item)
      )}
      {children.length > 0 ? (
        <ol
          aria-label={`Calls made by ${call.display_name} ${call.ref}`}
          className={nestedClassName}
        >
          <CallBranches
            nodes={children}
            renderCall={renderCall}
            parentNote={parentNote}
            className={className}
            nestedClassName={nestedClassName}
          />
        </ol>
      ) : null}
    </li>
  ))
}

/** The run's tool calls that no hypothesis cites, in the order they ran. */
function OtherCalls({
  caseId,
  workspaceId,
  calls,
  runCalls,
  title,
  citable,
}: {
  caseId: string
  workspaceId: string
  calls: ToolCallRead[]
  runCalls: ToolCallRead[]
  title: string
  /** How many of the calls could have been cited as evidence. */
  citable: number
}) {
  return (
    <Collapsible role="region" aria-label={title} className="border-t py-5">
      <CollapsibleTrigger className={cn(TRIGGER_CLASS, "items-center")}>
        <ChevronRightIcon className={CHEVRON_CLASS} />
        <span className="text-sm font-medium">{title}</span>
        <span className="ml-auto text-xs tabular-nums text-muted-foreground">
          {countLabel(calls.length, "call")}
          {citable > 0 ? `, ${citable} could have been cited` : ""}
        </span>
      </CollapsibleTrigger>
      <CollapsibleContent>
        <ol className="flex flex-col divide-y pl-[22px] pt-2">
          <CallBranches
            nodes={buildCallTree(calls, (call) => call, runCalls)}
            parentNote="Cited above"
            className="py-3"
            nestedClassName="mt-3 flex flex-col divide-y border-t pl-7"
            renderCall={(call) => (
              <TriageToolCallCard
                compact
                caseId={caseId}
                workspaceId={workspaceId}
                call={call}
              />
            )}
          />
        </ol>
      </CollapsibleContent>
    </Collapsible>
  )
}
