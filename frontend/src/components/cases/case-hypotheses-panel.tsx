"use client"

import {
  CircleCheckIcon,
  CircleDotIcon,
  CircleHelpIcon,
  CircleXIcon,
  ConeIcon,
  LibraryIcon,
  type LucideIcon,
  PlusIcon,
  UserIcon,
  WrenchIcon,
} from "lucide-react"
import Link from "next/link"
import { type ReactNode, useState } from "react"
import type {
  HypothesisRead,
  HypothesisStatus,
  HypothesisToolCallRead,
  ToolCallRead,
  ToolInputRead,
} from "@/client"
import { AddHypothesisDialog } from "@/components/cases/add-hypothesis-dialog"
import {
  getCategoryTextClass,
  STATUSES,
} from "@/components/cases/case-categories"
import { TriageStatusIcon } from "@/components/cases/triage-status-icon"
import { ListEmptyState } from "@/components/list-empty-state"
import { CenteredSpinner } from "@/components/loading/spinner"
import { AlertNotification } from "@/components/notifications"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { useCaseTriage } from "@/hooks/use-case-triage"
import {
  HYPOTHESIS_KIND_LABELS,
  HYPOTHESIS_STATUS_LABELS,
  isTriageActive,
  isTriageRerun,
  MITRE_TACTIC_LABELS,
  TOOL_CALL_STANCE_LABELS,
} from "@/lib/triage"
import { cn } from "@/lib/utils"

/** Selects the tool calls no hypothesis cites. */
const OTHER_CALLS_KEY = "other-calls"

const OTHER_CALLS_TITLE = "Other tool calls"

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

/** Props for {@link CaseHypothesesPanel}. */
export interface CaseHypothesesPanelProps {
  caseId: string
  workspaceId: string
}

/**
 * The Hypotheses tab of a case: the hypotheses on the left, and for the
 * selected one the tool calls the agent cited for or against it, each shown
 * as its stored query or input and a short result summary. The run's other
 * tool calls are listed under their own entry. Analysts can add a hypothesis,
 * which re-runs triage. The triage status and verdict are in the case sidebar.
 */
export function CaseHypothesesPanel({
  caseId,
  workspaceId,
}: CaseHypothesesPanelProps) {
  const [dialogOpen, setDialogOpen] = useState(false)
  const [selectedKey, setSelectedKey] = useState<string | null>(null)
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

  const hypotheses = caseTriage?.hypotheses ?? []
  const otherCalls = (caseTriage?.tool_calls ?? []).filter(
    (call) => !call.cited
  )
  const selected =
    hypotheses.find((hypothesis) => hypothesis.id === selectedKey) ?? null
  const showOtherCalls =
    otherCalls.length > 0 &&
    (selectedKey === OTHER_CALLS_KEY || hypotheses.length === 0)
  const shown = showOtherCalls ? null : (selected ?? hypotheses[0] ?? null)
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
  // The case details rail is hidden on this tab, so a run in progress or a
  // failed run is said here.
  let triageNote: ReactNode = null
  if (caseTriage && isTriageActive(caseTriage.status)) {
    let activeLabel = "Triage is running"
    if (caseTriage.status === "pending") {
      activeLabel = "Triage is queued"
    } else if (isTriageRerun(caseTriage.status, caseTriage.run_count)) {
      activeLabel = "Triage is re-running"
    }
    triageNote = (
      <p
        role="status"
        className="mb-1 flex items-center gap-2 px-2 py-1 text-xs text-muted-foreground"
      >
        <TriageStatusIcon status={caseTriage.status} />
        {activeLabel}
      </p>
    )
  } else if (caseTriage?.status === "failed") {
    triageNote = (
      <p
        role="alert"
        className="mb-1 flex items-start gap-2 px-2 py-1 text-xs text-muted-foreground"
      >
        <TriageStatusIcon status="failed" className="mt-0.5" />
        <span>
          Triage failed{caseTriage.error ? `: ${caseTriage.error}` : ""}
        </span>
      </p>
    )
  }
  let emptyDescription = "This case has not been triaged."
  if (caseTriage?.status === "failed") {
    emptyDescription = caseTriage.error
      ? `Triage failed: ${caseTriage.error}`
      : "Triage failed before the agent gave a hypothesis."
  } else if (caseTriage) {
    emptyDescription =
      "The triage agent has not given a hypothesis for this case."
  }
  const dialog = (
    <AddHypothesisDialog
      open={dialogOpen}
      onOpenChange={setDialogOpen}
      caseId={caseId}
      workspaceId={workspaceId}
    />
  )

  if (hypotheses.length === 0 && otherCalls.length === 0) {
    return (
      <>
        <ListEmptyState
          icon={ConeIcon}
          title="No hypotheses yet"
          description={emptyDescription}
        >
          {addButton}
        </ListEmptyState>
        {dialog}
      </>
    )
  }

  return (
    <div className="grid min-h-0 grid-cols-[clamp(240px,26%,380px)_minmax(0,1fr)] items-start [@container(max-width:640px)]:grid-cols-1 [@container(max-width:640px)]:gap-4">
      <nav
        aria-label="Hypotheses"
        className="group/hypotheses sticky top-0 flex flex-col gap-0.5 pr-4"
      >
        {triageNote}
        {hypotheses.map((hypothesis) => (
          <NavButton
            key={hypothesis.id}
            selected={shown?.id === hypothesis.id}
            onSelect={() => setSelectedKey(hypothesis.id)}
            icon={<HypothesisStatusIcon status={hypothesis.status} />}
            title={hypothesis.title}
            count={hypothesis.tool_calls?.length ?? 0}
          />
        ))}
        {otherCalls.length > 0 ? (
          <NavButton
            selected={showOtherCalls}
            onSelect={() => setSelectedKey(OTHER_CALLS_KEY)}
            icon={
              <WrenchIcon className="size-3.5 shrink-0 text-muted-foreground" />
            }
            title={OTHER_CALLS_TITLE}
            count={otherCalls.length}
          />
        ) : null}
        <button
          type="button"
          onClick={() => setDialogOpen(true)}
          className="flex w-full items-center gap-2 rounded-md py-1.5 pl-2 pr-2 text-left text-xs text-muted-foreground opacity-0 hover:bg-muted/60 hover:text-foreground focus-visible:opacity-100 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring group-hover/hypotheses:opacity-100 [@media(hover:none)]:opacity-100"
        >
          <PlusIcon className="size-3.5 shrink-0" />
          Add hypothesis
        </button>
      </nav>
      <div className="flex min-w-0 flex-col gap-6 pl-2 [@container(max-width:640px)]:pl-0">
        {caseTriage?.summary ? (
          <p className="border-b pb-4 text-xs text-muted-foreground">
            {caseTriage.summary}
          </p>
        ) : null}
        {shown ? (
          <HypothesisDetail hypothesis={shown} workspaceId={workspaceId} />
        ) : null}
        {showOtherCalls ? (
          <section
            aria-label={OTHER_CALLS_TITLE}
            className="flex flex-col gap-3"
          >
            <h3 className="text-sm font-medium">{OTHER_CALLS_TITLE}</h3>
            <ul className="flex flex-col divide-y">
              {otherCalls.map((call) => (
                <li key={call.id} className="py-3">
                  <ToolCallCard call={call} input={call.input} />
                </li>
              ))}
            </ul>
          </section>
        ) : null}
      </div>
      {dialog}
    </div>
  )
}

function HypothesisStatusIcon({ status }: { status: HypothesisStatus }) {
  const Icon = STATUS_ICONS[status]
  return (
    <Icon
      aria-label={HYPOTHESIS_STATUS_LABELS[status]}
      className={cn("size-3.5 shrink-0", STATUS_ICON_CLASS[status])}
    />
  )
}

function NavButton({
  selected,
  onSelect,
  icon,
  title,
  count,
}: {
  selected: boolean
  onSelect: () => void
  icon: ReactNode
  title: string
  /** How many tool calls the entry holds. */
  count: number
}) {
  return (
    <button
      type="button"
      aria-current={selected ? "true" : undefined}
      onClick={onSelect}
      className={cn(
        "flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs hover:bg-muted/60 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
        selected && "bg-muted"
      )}
    >
      {icon}
      <span className="min-w-0 flex-1 truncate">{title}</span>
      <span className="shrink-0 tabular-nums text-muted-foreground">
        {count}
      </span>
    </button>
  )
}

function HypothesisDetail({
  hypothesis,
  workspaceId,
}: {
  hypothesis: HypothesisRead
  workspaceId: string
}) {
  const citations = hypothesis.tool_calls ?? []
  const text = hypothesis.explanation || hypothesis.statement
  return (
    <section aria-label={hypothesis.title} className="flex flex-col gap-3">
      <div className="flex flex-col gap-1.5">
        <h3 className="flex items-center gap-2 text-sm font-medium">
          <HypothesisStatusIcon status={hypothesis.status} />
          {hypothesis.title}
        </h3>
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge variant="outline" className={BADGE_CLASS}>
            {HYPOTHESIS_KIND_LABELS[hypothesis.kind]}
          </Badge>
          <Badge variant="outline" className={BADGE_CLASS}>
            {HYPOTHESIS_STATUS_LABELS[hypothesis.status]}
          </Badge>
          {hypothesis.mitre_tactic ? (
            <Badge variant="outline" className={BADGE_CLASS}>
              {MITRE_TACTIC_LABELS[hypothesis.mitre_tactic]}
              {hypothesis.mitre_technique
                ? ` ${hypothesis.mitre_technique}`
                : ""}
            </Badge>
          ) : null}
          {hypothesis.card_id ? (
            <Link
              href={`/workspaces/${workspaceId}/cases/hypotheses?card=${encodeURIComponent(hypothesis.card_id)}`}
              className="inline-flex h-5 items-center gap-1 rounded-md border px-1.5 text-[11px] font-normal text-muted-foreground hover:bg-muted/60 hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring"
            >
              <LibraryIcon className="size-3 shrink-0" />
              {hypothesis.card_title ?? "Hypothesis card"}
            </Link>
          ) : null}
          {hypothesis.source === "analyst" ? (
            <Badge variant="outline" className={BADGE_CLASS}>
              <UserIcon className="mr-1 size-3" />
              Added by an analyst
            </Badge>
          ) : null}
        </div>
        {text ? <p className="text-xs text-muted-foreground">{text}</p> : null}
      </div>
      {citations.length === 0 ? (
        <p className="text-xs text-muted-foreground">
          No tool call is cited for this hypothesis.
        </p>
      ) : (
        <ul className="flex flex-col divide-y">
          {citations.map((citation) => (
            <li key={citation.tool_call.id} className="py-3">
              <ToolCallCard
                call={citation.tool_call}
                input={citation.input}
                citation={citation}
              />
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}

/** A highlighted result value as one line of text. */
function highlightText(value: unknown): string {
  if (typeof value === "string") {
    return value
  }
  return JSON.stringify(value) ?? ""
}

/**
 * One tool call without its raw JSON: the tool, the stored query or input
 * under its label, and what the result showed.
 */
function ToolCallCard({
  call,
  input,
  citation,
}: {
  call: ToolCallRead
  input: ToolInputRead | null
  citation?: HypothesisToolCallRead
}) {
  const highlights = citation?.highlights ?? []
  const summary = citation?.result_summary || call.result_preview
  return (
    <div className="flex min-w-0 flex-col gap-2 text-xs">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="font-medium">{call.display_name}</span>
        {call.integration ? (
          <span className="text-muted-foreground">{call.integration}</span>
        ) : null}
        {citation ? (
          <Badge variant="outline" className={BADGE_CLASS}>
            {TOOL_CALL_STANCE_LABELS[citation.stance]}
          </Badge>
        ) : null}
        {call.status === "failed" ? (
          <Badge variant="outline" className={BADGE_CLASS}>
            Failed
          </Badge>
        ) : null}
        {call.duration_ms !== null ? (
          <span className="ml-auto tabular-nums text-muted-foreground">
            {call.duration_ms} ms
          </span>
        ) : null}
      </div>
      {input ? (
        <div className="flex min-w-0 items-start gap-2">
          <Badge variant="outline" className={cn(BADGE_CLASS, "shrink-0")}>
            {input.label}
          </Badge>
          <code className="min-w-0 whitespace-pre-wrap break-words font-mono text-[11px]">
            {input.value}
            {input.truncated ? " ..." : ""}
          </code>
        </div>
      ) : null}
      {call.error ? (
        <p role="alert" className="text-muted-foreground">
          {call.error}
        </p>
      ) : null}
      {summary ? <p>{summary}</p> : null}
      {highlights.length > 0 ? (
        <ul className="flex flex-col gap-1">
          {highlights.map((highlight) => (
            <li key={highlight.path} className="flex min-w-0 gap-2">
              <span className="shrink-0 font-mono text-[11px] text-muted-foreground">
                {highlight.path}
              </span>
              <code className="min-w-0 break-words font-mono text-[11px]">
                {highlightText(highlight.value)}
              </code>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  )
}
